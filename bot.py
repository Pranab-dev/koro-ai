import asyncio
import os
import random
import time
from collections import deque
from typing import Optional, Union

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

import memory
from ai import ask_friend, get_mode, set_mode

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GITHUB = "https://github.com/Pranab-dev/koro-ai"

# =========================
# TUNABLE MEMORY SETTINGS
# =========================

# true  = collect every channel & sub-channel Koro can actively see & read history in
# false = public visible channels only by default (safer for public/verified bots)
INCLUDE_ALL_VISIBLE_CHANNELS = (
    os.getenv("KORO_INCLUDE_PRIVATE", "true").lower() == "true"
)
memory.set_include_private_default(INCLUDE_ALL_VISIBLE_CHANNELS)

IMPORT_PAGE_SIZE = max(10, min(100, int(os.getenv("KORO_IMPORT_PAGE_SIZE", "100"))))
IMPORT_PAGE_DELAY = float(os.getenv("KORO_IMPORT_DELAY", "2.0"))
IMPORT_CHANNEL_DELAY = float(os.getenv("KORO_CHANNEL_DELAY", "2.5"))
FLUSH_INTERVAL_SECONDS = float(os.getenv("KORO_FLUSH_INTERVAL", "10.0"))
FLUSH_MAX_BATCH = int(os.getenv("KORO_FLUSH_MAX_BATCH", "100"))

_AVOID_NOTICE_KEYWORDS = ("welcome", "rule", "boost", "announce", "log", "verify")
_PREFER_NOTICE_KEYWORDS = ("general", "chat")

ChannelParam = Optional[
    Union[discord.TextChannel, discord.VoiceChannel, discord.ForumChannel]
]

start_time = time.time()

# INTENTS — keep privileged intents.members off to minimize RAM & CPU overhead
intents = discord.Intents.default()
intents.message_content = True


# =========================
# BACKGROUND BUFFERS & QUEUE
# =========================

_pending_inserts = []
_pending_edits = []
_pending_deletes = []
_pending_channels = {}       # channel_id -> (channel_id, guild_id, parent_id, name, is_private)
_flush_lock = asyncio.Lock()

_import_queue = deque()      # deque[(guild_id, channel_id)]
_queued_keys = set()
_thread_refs = {}            # temporary ref only while an archived thread is queued
_current_import = None

_startup_done = False
_shutting_down = False
_worker_task: Optional[asyncio.Task] = None
_flush_task: Optional[asyncio.Task] = None


def _build_notice_text() -> str:
    scope = (
        "channels and threads Koro can actively view and read history in"
        if INCLUDE_ALL_VISIBLE_CHANNELS
        else "public channels and public threads Koro can actively view and read"
    )
    return (
        "🧠 **Koro server memory notice**\n\n"
        f"Koro is enabling server memory for {scope}. Channels Koro cannot "
        "see are skipped automatically; server owners/admins can grant access "
        "or use `/memory channel-enable` and `/memory channel-disable` at any "
        "time. Search results are strictly filtered by each member's Discord "
        "channel permissions. Use `/memory status` to check progress, "
        "`/memory disable` to stop collection, and `/memory clear` to "
        "permanently delete the archive."
    )


MEMORY_NOTICE = _build_notice_text()


# =========================
# PERMISSION & CHANNEL HELPERS
# =========================

def is_server_admin(member) -> bool:
    if not isinstance(member, discord.Member):
        return False
    return (
        member.id == member.guild.owner_id
        or member.guild_permissions.administrator
    )


def _parent_id(channel) -> Optional[int]:
    if isinstance(channel, discord.Thread) and channel.parent_id is not None:
        return int(channel.parent_id)
    return None


def is_private_channel(channel) -> bool:
    """True if hidden from @everyone (including threads inside private parents)."""
    if isinstance(channel, discord.Thread):
        if channel.is_private():
            return True
        parent = channel.parent
        if parent is None:
            return True
        return not parent.permissions_for(channel.guild.default_role).view_channel

    guild = getattr(channel, "guild", None)
    if guild is None:
        return True

    return not channel.permissions_for(guild.default_role).view_channel


def can_bot_read_history(channel) -> bool:
    """True only if Koro can actively view the channel and read its message history."""
    guild = getattr(channel, "guild", None)
    if guild is None or guild.me is None:
        return False

    try:
        perms = channel.permissions_for(guild.me)
        return perms.view_channel and perms.read_message_history
    except (AttributeError, discord.DiscordException):
        return False


def eligible_for_memory(channel) -> bool:
    guild = getattr(channel, "guild", None)
    if guild is None:
        return False

    if not isinstance(
        channel,
        (discord.TextChannel, discord.VoiceChannel, discord.Thread, discord.ForumChannel),
    ):
        return False

    # Skip any channel or sub-channel Koro cannot actively see & read history in.
    if not can_bot_read_history(channel):
        return False

    return memory.is_channel_enabled(
        guild.id,
        channel.id,
        is_private=is_private_channel(channel),
        parent_id=_parent_id(channel),
    )


def _channel_meta_tuple(channel):
    return (
        int(channel.id),
        int(channel.guild.id),
        _parent_id(channel),
        str(getattr(channel, "name", "") or "")[:100],
        int(is_private_channel(channel)),
    )


def _message_to_tuple(message):
    content = (message.content or "").strip()
    if not content or content.startswith("!"):
        return None
    return (
        int(message.id),
        int(message.guild.id),
        int(message.channel.id),
        int(message.author.id),
        str(message.author.display_name)[:200],
        content[:memory.MAX_MESSAGE_LENGTH],
        message.created_at.timestamp(),
    )


def get_searchable_channels(guild: discord.Guild, member: discord.Member) -> list:
    """
    Return channel/thread IDs that BOTH the requesting member and Koro
    can actively view/read AND that have memory enabled.
    """
    bot_member = guild.me
    if bot_member is None:
        return []

    allowed = set()
    readable_parents = set()

    for channel in (*guild.text_channels, *guild.voice_channels, *guild.forums):
        try:
            u_perms = channel.permissions_for(member)
            b_perms = channel.permissions_for(bot_member)
            if (
                u_perms.view_channel
                and u_perms.read_message_history
                and b_perms.view_channel
                and b_perms.read_message_history
            ):
                if memory.is_channel_enabled(
                    guild.id,
                    channel.id,
                    is_private=is_private_channel(channel),
                ):
                    readable_parents.add(channel.id)
                    if not isinstance(channel, discord.ForumChannel):
                        allowed.add(channel.id)
        except (AttributeError, discord.DiscordException):
            continue

    active_thread_ids = set()
    for thread in guild.threads:
        active_thread_ids.add(thread.id)
        try:
            u_perms = thread.permissions_for(member)
            b_perms = thread.permissions_for(bot_member)
            if (
                u_perms.view_channel
                and u_perms.read_message_history
                and b_perms.view_channel
                and b_perms.read_message_history
            ):
                if memory.is_channel_enabled(
                    guild.id,
                    thread.id,
                    is_private=is_private_channel(thread),
                    parent_id=_parent_id(thread),
                ):
                    allowed.add(thread.id)
        except (AttributeError, discord.DiscordException):
            continue

    # Archived public threads inherit readability from their parent channel.
    for cid, parent_id, _name, is_priv in memory.get_guild_channels(guild.id):
        if cid in active_thread_ids or cid in allowed:
            continue
        if parent_id is None or is_priv:
            continue
        if parent_id in readable_parents and memory.is_channel_enabled(
            guild.id,
            cid,
            is_private=False,
            parent_id=parent_id,
        ):
            allowed.add(cid)

    return list(allowed)


# =========================
# BUFFER FLUSH LOOP
# =========================

async def flush_live_buffers():
    async with _flush_lock:
        if not (
            _pending_inserts
            or _pending_edits
            or _pending_deletes
            or _pending_channels
        ):
            return

        inserts = _pending_inserts[:]
        edits = _pending_edits[:]
        deletes = _pending_deletes[:]
        channels = list(_pending_channels.values())

        _pending_inserts.clear()
        _pending_edits.clear()
        _pending_deletes.clear()
        _pending_channels.clear()

        try:
            await asyncio.to_thread(
                memory.flush_batch,
                inserts,
                edits,
                deletes,
                channels,
            )
        except Exception as exc:
            print(f"MEMORY FLUSH ERROR: {exc}")


def _purge_buffers(
    guild_id: int,
    channel_id: Optional[int] = None,
    child_ids: Optional[set] = None,
):
    """Drop queued uncommitted writes before clearing a guild/channel archive."""
    if channel_id is None:
        _pending_inserts[:] = [r for r in _pending_inserts if r[1] != guild_id]
        _pending_edits[:] = [r for r in _pending_edits if r[1] != guild_id]
        _pending_deletes[:] = [r for r in _pending_deletes if r[0] != guild_id]
        for cid in [k for k, v in _pending_channels.items() if v[1] == guild_id]:
            _pending_channels.pop(cid, None)
    else:
        blocked = {channel_id}
        if child_ids:
            blocked.update(child_ids)
        _pending_inserts[:] = [r for r in _pending_inserts if r[2] not in blocked]
        _pending_edits[:] = [r for r in _pending_edits if r[2] not in blocked]
        for cid in blocked:
            _pending_channels.pop(cid, None)


async def _flush_loop():
    while not _shutting_down:
        try:
            await asyncio.sleep(FLUSH_INTERVAL_SECONDS)
            await flush_live_buffers()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            print(f"MEMORY FLUSH LOOP ERROR: {exc}")


# =========================
# SINGLE GLOBAL BACKFILL WORKER
# =========================

def enqueue_channel(channel, allow_thread_ref: bool = False):
    """Queue a visible channel or sub-channel once for the single sequential worker."""
    guild = getattr(channel, "guild", None)
    if guild is None or not eligible_for_memory(channel):
        return

    key = (guild.id, channel.id)
    if key in _queued_keys or key == _current_import:
        return

    _queued_keys.add(key)
    _import_queue.append(key)
    if allow_thread_ref and isinstance(channel, discord.Thread):
        _thread_refs[channel.id] = channel


def enqueue_guild(guild: discord.Guild):
    """Queue every text, voice-text, forum, and active thread Koro can actively see."""
    if not memory.is_guild_enabled(guild.id):
        return

    for channel in (*guild.text_channels, *guild.voice_channels, *guild.forums):
        enqueue_channel(channel)
    for thread in guild.threads:
        enqueue_channel(thread)


async def _enqueue_archived_threads(channel) -> bool:
    """Discover archived threads/posts Koro can actively see inside the single worker."""
    guild = channel.guild
    if not can_bot_read_history(channel):
        return False

    if isinstance(channel, discord.ForumChannel):
        # Forum channels only have public posts (no private/joined kwargs).
        call_kwargs_list = [{"limit": None}]
    elif isinstance(channel, discord.TextChannel):
        call_kwargs_list = [{"limit": None, "private": False}]
        if INCLUDE_ALL_VISIBLE_CHANNELS:
            perms = channel.permissions_for(guild.me)
            if perms.manage_threads:
                call_kwargs_list.append(
                    {"limit": None, "private": True, "joined": False}
                )
            else:
                call_kwargs_list.append(
                    {"limit": None, "private": True, "joined": True}
                )
    else:
        return True

    count = 0
    for kwargs in call_kwargs_list:
        if _shutting_down or not memory.is_guild_enabled(guild.id):
            return False
        try:
            async for thread in channel.archived_threads(**kwargs):
                if _shutting_down or not memory.is_guild_enabled(guild.id):
                    return False
                if eligible_for_memory(thread):
                    enqueue_channel(thread, allow_thread_ref=True)
                count += 1
                if count % 25 == 0:
                    await asyncio.sleep(1.0)
        except (discord.Forbidden, discord.HTTPException, ValueError, AttributeError):
            continue

    return True


async def _process_channel(guild: discord.Guild, channel):
    """Backfill one visible channel oldest->newest in throttled 100-message pages."""
    if not can_bot_read_history(channel):
        return

    progress = await asyncio.to_thread(
        memory.get_import_progress,
        guild.id,
        channel.id,
    )
    meta = _channel_meta_tuple(channel)

    # ForumChannel stores messages only inside child threads/posts.
    if not isinstance(channel, discord.ForumChannel):
        last_id = progress["last_message_id"]
        cached_last_id = getattr(channel, "last_message_id", None)

        # Fast-skip: 0 HTTP calls if already caught up to Gateway's last_message_id.
        already_caught_up = (
            progress["complete"]
            and last_id is not None
            and cached_last_id is not None
            and int(last_id) >= int(cached_last_id)
        )

        if not already_caught_up:
            after = discord.Object(id=int(last_id)) if last_id else None
            is_priv = is_private_channel(channel)
            pid = _parent_id(channel)

            while not _shutting_down:
                if not memory.is_guild_enabled(guild.id):
                    return
                if not can_bot_read_history(channel):
                    return
                if not memory.is_channel_enabled(
                    guild.id,
                    channel.id,
                    is_private=is_priv,
                    parent_id=pid,
                ):
                    return

                try:
                    page = [
                        msg
                        async for msg in channel.history(
                            limit=IMPORT_PAGE_SIZE,
                            oldest_first=True,
                            after=after,
                        )
                    ]
                except discord.Forbidden:
                    # Skip without marking complete so granting access later picks it up.
                    print(
                        f"MEMORY SKIPPED (no access): "
                        f"{guild.name} / #{channel.name}"
                    )
                    return
                except discord.HTTPException as exc:
                    retry_after = 30.0
                    if exc.response is not None:
                        hdr = exc.response.headers.get("Retry-After")
                        if hdr:
                            try:
                                retry_after = max(5.0, min(300.0, float(hdr)))
                            except ValueError:
                                pass
                    print(
                        f"MEMORY PAUSED ({exc.status}) on {guild.name} / "
                        f"#{channel.name}; waiting {retry_after:.0f}s"
                    )
                    await asyncio.sleep(retry_after)
                    return

                if not page:
                    await asyncio.to_thread(
                        memory.save_import_page,
                        guild.id,
                        channel.id,
                        [],
                        last_id,
                        True,
                        meta,
                    )
                    break

                records = []
                for msg in page:
                    if msg.author.bot:
                        continue
                    tup = _message_to_tuple(msg)
                    if tup is not None:
                        records.append(tup)

                last_id = int(page[-1].id)
                done = len(page) < IMPORT_PAGE_SIZE

                await asyncio.to_thread(
                    memory.save_import_page,
                    guild.id,
                    channel.id,
                    records,
                    last_id,
                    done,
                    meta,
                )

                if done:
                    break

                after = discord.Object(id=last_id)
                await asyncio.sleep(IMPORT_PAGE_DELAY)

    # Queue archived threads/posts once per readable parent channel.
    if (
        isinstance(channel, (discord.TextChannel, discord.ForumChannel))
        and not progress["threads_complete"]
        and not _shutting_down
        and memory.is_guild_enabled(guild.id)
    ):
        threads_ok = await _enqueue_archived_threads(channel)
        if threads_ok:
            await asyncio.to_thread(memory.mark_threads_complete, guild.id, channel.id)


async def _import_worker():
    global _current_import
    while not _shutting_down:
        try:
            if not _import_queue:
                await asyncio.sleep(5.0)
                continue

            key = _import_queue.popleft()
            _queued_keys.discard(key)
            _current_import = key
            guild_id, channel_id = key

            try:
                guild = bot.get_guild(guild_id)
                if guild is None or not memory.is_guild_enabled(guild_id):
                    continue

                channel = guild.get_channel_or_thread(channel_id) or _thread_refs.pop(
                    channel_id, None
                )
                if channel is None or not eligible_for_memory(channel):
                    continue

                await _process_channel(guild, channel)
            except Exception as exc:
                print(f"MEMORY WORKER ERROR ({guild_id}/{channel_id}): {exc}")
            finally:
                _thread_refs.pop(channel_id, None)
                _current_import = None

            await asyncio.sleep(IMPORT_CHANNEL_DELAY)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            print(f"MEMORY WORKER LOOP ERROR: {exc}")
            await asyncio.sleep(10.0)


def _notice_channel_candidates(guild: discord.Guild) -> list:
    """Order public writable channels for the one-time notice."""
    candidates = []
    preferred = []
    neutral = []
    avoided = []

    if guild.system_channel is not None:
        sys_name = guild.system_channel.name.lower()
        if not any(kw in sys_name for kw in _AVOID_NOTICE_KEYWORDS):
            candidates.append(guild.system_channel)

    for ch in guild.text_channels:
        if ch in candidates or is_private_channel(ch):
            continue
        name = ch.name.lower()
        if any(kw in name for kw in _AVOID_NOTICE_KEYWORDS):
            avoided.append(ch)
        elif any(kw in name for kw in _PREFER_NOTICE_KEYWORDS):
            preferred.append(ch)
        else:
            neutral.append(ch)

    candidates.extend(preferred)
    candidates.extend(neutral)
    candidates.extend(avoided)
    if guild.system_channel is not None and guild.system_channel not in candidates:
        candidates.append(guild.system_channel)
    return candidates


async def ensure_automatic_memory(guild: discord.Guild):
    """Post notice on first setup, then queue all channels Koro can actively see."""
    try:
        if memory.has_memory_notice(guild.id):
            if memory.is_guild_enabled(guild.id):
                enqueue_guild(guild)
            return

        for channel in _notice_channel_candidates(guild):
            if is_private_channel(channel):
                continue
            try:
                perms = channel.permissions_for(guild.me)
                if not (perms.view_channel and perms.send_messages):
                    continue

                await channel.send(MEMORY_NOTICE)
                await asyncio.to_thread(
                    memory.activate_guild_memory,
                    guild.id,
                    channel.id,
                )
                print(f"AUTOMATIC MEMORY ENABLED: {guild.name} in #{channel.name}")
                enqueue_guild(guild)
                return
            except (discord.Forbidden, discord.HTTPException) as exc:
                print(
                    f"Could not post memory notice in "
                    f"{guild.name} / #{channel.name}: {exc}"
                )

        print(
            f"AUTOMATIC MEMORY NOT ENABLED for {guild.name}: "
            "Could not post the collection notice."
        )
    except Exception as exc:
        print(f"AUTOMATIC MEMORY SETUP ERROR for {guild.name}: {exc}")


# =========================
# BOT CLASS (GRACEFUL SHUTDOWN)
# =========================

class KoroBot(commands.Bot):
    async def close(self):
        global _shutting_down
        _shutting_down = True

        tasks = [t for t in (_worker_task, _flush_task) if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        await flush_live_buffers()
        await asyncio.to_thread(memory.close)
        await super().close()


bot = KoroBot(
    command_prefix="!",
    intents=intents,
    help_command=None,
)


# =========================
# LIVE MEMORY EVENTS (ZERO DB CALLS ON HOT PATH)
# =========================

@bot.listen("on_message")
async def memory_on_message(message: discord.Message):
    if message.guild is None or message.author.bot:
        return
    if not memory.is_guild_enabled(message.guild.id):
        return
    if not isinstance(
        message.channel,
        (discord.TextChannel, discord.VoiceChannel, discord.Thread),
    ):
        return
    if not can_bot_read_history(message.channel):
        return
    if not memory.is_channel_enabled(
        message.guild.id,
        message.channel.id,
        is_private=is_private_channel(message.channel),
        parent_id=_parent_id(message.channel),
    ):
        return

    tup = _message_to_tuple(message)
    if tup is None:
        return

    _pending_channels[message.channel.id] = _channel_meta_tuple(message.channel)
    _pending_inserts.append(tup)

    if len(_pending_inserts) >= FLUSH_MAX_BATCH:
        asyncio.create_task(flush_live_buffers())


@bot.listen("on_message_edit")
async def memory_on_message_edit(before: discord.Message, after: discord.Message):
    if after.guild is None:
        return
    if not memory.is_guild_enabled(after.guild.id):
        return
    if not isinstance(
        after.channel,
        (discord.TextChannel, discord.VoiceChannel, discord.Thread),
    ):
        return

    if after.author.bot or not (after.content or "").strip() or after.content.startswith("!"):
        _pending_deletes.append((int(after.guild.id), int(after.id)))
        return

    if not can_bot_read_history(after.channel):
        return
    if not memory.is_channel_enabled(
        after.guild.id,
        after.channel.id,
        is_private=is_private_channel(after.channel),
        parent_id=_parent_id(after.channel),
    ):
        return

    tup = _message_to_tuple(after)
    if tup is None:
        return

    edited_ts = (
        after.edited_at.timestamp() if after.edited_at is not None else time.time()
    )
    _pending_channels[after.channel.id] = _channel_meta_tuple(after.channel)
    _pending_edits.append((*tup, edited_ts))


@bot.listen("on_message_delete")
async def memory_on_message_delete(message: discord.Message):
    if message.guild is None:
        return
    if not memory.is_guild_enabled(message.guild.id):
        return
    _pending_deletes.append((int(message.guild.id), int(message.id)))


# =========================
# MEMORY SLASH COMMANDS
# =========================

memory_group = app_commands.Group(
    name="memory",
    description="Manage Koro's server-specific memory",
)


@memory_group.command(
    name="status",
    description="View this server's memory status",
)
async def memory_status(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message(
            "Use this command inside a server.",
            ephemeral=True,
        )
        return

    guild = interaction.guild
    stats = await asyncio.to_thread(memory.get_stats, guild.id)
    queued_here = sum(1 for gid, _ in _import_queue if gid == guild.id)
    if _current_import is not None and _current_import[0] == guild.id:
        queued_here += 1

    all_channels = (
        *guild.text_channels,
        *guild.voice_channels,
        *guild.forums,
        *guild.threads,
    )
    visible_count = sum(1 for ch in all_channels if can_bot_read_history(ch))
    skipped_count = len(all_channels) - visible_count

    backfill_text = f"Syncing ({queued_here} queued)" if queued_here else "Up to date"

    embed = discord.Embed(title="🧠 Koro Memory Status", color=discord.Color.blue())
    embed.add_field(
        name="Collection",
        value="Enabled" if stats["enabled"] else "Disabled",
        inline=True,
    )
    embed.add_field(
        name="Archived messages",
        value=f"{stats['messages']:,}",
        inline=True,
    )
    embed.add_field(
        name="Channels stored",
        value=str(stats["channels"]),
        inline=True,
    )
    embed.add_field(
        name="Active visibility",
        value=f"{visible_count} visible / {skipped_count} skipped",
        inline=True,
    )
    embed.add_field(name="Backfill", value=backfill_text, inline=True)
    embed.add_field(
        name="Collection notice",
        value="Acknowledged" if stats["notice_acknowledged"] else "Not acknowledged",
        inline=True,
    )

    await interaction.response.send_message(embed=embed, ephemeral=True)


@memory_group.command(
    name="enable",
    description="Enable server memory after displaying the collection notice",
)
async def memory_enable(interaction: discord.Interaction):
    if interaction.guild is None or not is_server_admin(interaction.user):
        await interaction.response.send_message(
            "Server owner or administrator permission is required.",
            ephemeral=True,
        )
        return

    notice = (
        f"{MEMORY_NOTICE}\n\n"
        "The server owner or an administrator must confirm below to enable collection."
    )
    await interaction.response.send_message(
        notice,
        view=MemoryEnableView(interaction.guild.id),
    )


@memory_group.command(
    name="disable",
    description="Stop collecting new messages in this server",
)
async def memory_disable(interaction: discord.Interaction):
    if interaction.guild is None or not is_server_admin(interaction.user):
        await interaction.response.send_message(
            "Server owner or administrator permission is required.",
            ephemeral=True,
        )
        return

    await asyncio.to_thread(
        memory.set_guild_enabled,
        interaction.guild.id,
        False,
        interaction.user.id,
    )
    async with _flush_lock:
        _purge_buffers(interaction.guild.id)

    await interaction.response.send_message(
        "⏸️ Server memory is disabled. New messages will not be collected. "
        "Previously archived messages remain until cleared.",
        ephemeral=True,
    )


@memory_group.command(
    name="channel-enable",
    description="Enable memory for a channel or sub-channel",
)
@app_commands.describe(
    channel="Channel to enable (leave blank for the current channel or thread)"
)
async def memory_channel_enable(
    interaction: discord.Interaction,
    channel: ChannelParam = None,
):
    if interaction.guild is None or not is_server_admin(interaction.user):
        await interaction.response.send_message(
            "Server owner or administrator permission is required.",
            ephemeral=True,
        )
        return

    target = channel or interaction.channel
    if (
        target is None
        or not isinstance(
            target,
            (discord.TextChannel, discord.VoiceChannel, discord.ForumChannel, discord.Thread),
        )
        or target.guild.id != interaction.guild.id
    ):
        await interaction.response.send_message(
            "Choose a text channel, voice channel, forum, or run this inside a thread.",
            ephemeral=True,
        )
        return

    await asyncio.to_thread(
        memory.set_channel_enabled,
        interaction.guild.id,
        target.id,
        True,
        interaction.user.id,
    )

    if not can_bot_read_history(target):
        await interaction.response.send_message(
            f"ℹ️ {target.mention} is turned **on** in Koro's settings, but Koro "
            "cannot actively see it yet. Grant Koro **View Channel** and "
            "**Read Message History** permissions on it and Koro will "
            "automatically start saving past and new messages.",
            ephemeral=True,
        )
        return

    if memory.is_guild_enabled(interaction.guild.id):
        enqueue_channel(target)
        if isinstance(target, (discord.TextChannel, discord.ForumChannel)):
            for thread in target.threads:
                enqueue_channel(thread)
        status_note = "queued for sync (past and new messages)."
    else:
        status_note = "saved, but server memory is currently disabled (run `/memory enable` first)."

    await interaction.response.send_message(
        f"✅ {target.mention} is enabled for memory and {status_note}",
        ephemeral=True,
    )


@memory_group.command(
    name="channel-disable",
    description="Disable memory for a channel or sub-channel and clear its archive",
)
@app_commands.describe(
    channel="Channel to disable (leave blank for the current channel or thread)"
)
async def memory_channel_disable(
    interaction: discord.Interaction,
    channel: ChannelParam = None,
):
    if interaction.guild is None or not is_server_admin(interaction.user):
        await interaction.response.send_message(
            "Server owner or administrator permission is required.",
            ephemeral=True,
        )
        return

    target = channel or interaction.channel
    if (
        target is None
        or not isinstance(
            target,
            (discord.TextChannel, discord.VoiceChannel, discord.ForumChannel, discord.Thread),
        )
        or target.guild.id != interaction.guild.id
    ):
        await interaction.response.send_message(
            "Choose a text channel, voice channel, forum, or run this inside a thread.",
            ephemeral=True,
        )
        return

    await asyncio.to_thread(
        memory.set_channel_enabled,
        interaction.guild.id,
        target.id,
        False,
        interaction.user.id,
    )

    child_ids = set()
    if isinstance(target, (discord.TextChannel, discord.ForumChannel)):
        child_ids = {t.id for t in target.threads}

    async with _flush_lock:
        _purge_buffers(interaction.guild.id, target.id, child_ids=child_ids)
        deleted = await asyncio.to_thread(
            memory.clear_channel_memory,
            interaction.guild.id,
            target.id,
        )

    await interaction.response.send_message(
        f"🔒 {target.mention} (and any child threads) is disabled for memory. "
        f"Removed {deleted:,} archived messages.",
        ephemeral=True,
    )


@memory_group.command(
    name="search",
    description="Search this server's accessible memory",
)
@app_commands.describe(query="Keywords to search for")
async def memory_search(interaction: discord.Interaction, query: str):
    if interaction.guild is None:
        await interaction.response.send_message(
            "Use this command inside a server.",
            ephemeral=True,
        )
        return

    if not memory.is_guild_enabled(interaction.guild.id):
        await interaction.response.send_message(
            "Server memory is disabled.",
            ephemeral=True,
        )
        return

    allowed_channels = await asyncio.to_thread(
        get_searchable_channels,
        interaction.guild,
        interaction.user,
    )

    results = await asyncio.to_thread(
        memory.search_messages,
        interaction.guild.id,
        query,
        allowed_channels,
        8,
    )

    if not results:
        await interaction.response.send_message(
            "No matching messages found in channels you can access.",
            ephemeral=True,
        )
        return

    lines = []
    for row in results:
        cid = int(row["channel_id"])
        channel = interaction.guild.get_channel_or_thread(cid)
        if channel is not None:
            channel_label = channel.mention
        else:
            name = await asyncio.to_thread(memory.get_channel_name, cid)
            channel_label = f"#{name}"
        snippet = row["content"].replace("\n", " ")[:300]
        lines.append(f"**{row['author_name']}** in {channel_label}:\n{snippet}")

    await interaction.response.send_message(
        "\n\n".join(lines)[:1900],
        ephemeral=True,
    )


class MemoryEnableView(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=120)
        self.guild_id = guild_id

    @discord.ui.button(
        label="Confirm and enable",
        style=discord.ButtonStyle.success,
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if (
            interaction.guild is None
            or interaction.guild.id != self.guild_id
            or not is_server_admin(interaction.user)
        ):
            await interaction.response.send_message(
                "Only the server owner or an administrator can confirm.",
                ephemeral=True,
            )
            return

        await asyncio.to_thread(
            memory.set_guild_enabled,
            self.guild_id,
            True,
            interaction.user.id,
            True,
        )
        enqueue_guild(interaction.guild)

        for child in self.children:
            child.disabled = True

        await interaction.response.edit_message(
            content=(
                "✅ Server memory is enabled and visible channels are queued for background sync."
            ),
            view=self,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        for child in self.children:
            child.disabled = True

        await interaction.response.edit_message(
            content="Memory setup cancelled. Collection remains disabled.",
            view=self,
        )


class MemoryClearView(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=60)
        self.guild_id = guild_id

    @discord.ui.button(
        label="Permanently clear archive",
        style=discord.ButtonStyle.danger,
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if (
            interaction.guild is None
            or interaction.guild.id != self.guild_id
            or not is_server_admin(interaction.user)
        ):
            await interaction.response.send_message(
                "Only the server owner or an administrator can clear memory.",
                ephemeral=True,
            )
            return

        async with _flush_lock:
            _purge_buffers(self.guild_id)
            deleted = await asyncio.to_thread(
                memory.clear_guild_memory,
                self.guild_id,
            )

        for child in self.children:
            child.disabled = True

        await interaction.response.edit_message(
            content=f"🗑️ Cleared {deleted:,} archived messages for this server.",
            view=self,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        for child in self.children:
            child.disabled = True

        await interaction.response.edit_message(
            content="Archive clearing cancelled.",
            view=self,
        )


@memory_group.command(
    name="clear",
    description="Permanently delete this server's archived messages",
)
async def memory_clear(interaction: discord.Interaction):
    if interaction.guild is None or not is_server_admin(interaction.user):
        await interaction.response.send_message(
            "Server owner or administrator permission is required.",
            ephemeral=True,
        )
        return

    await interaction.response.send_message(
        "⚠️ **Permanently delete this server's archived messages?** "
        "This cannot be undone. Server settings will remain unchanged.",
        view=MemoryClearView(interaction.guild.id),
        ephemeral=True,
    )


bot.tree.add_command(memory_group)


# =========================
# LIFECYCLE EVENTS
# =========================

@bot.event
async def on_ready():
    global _startup_done, _worker_task, _flush_task

    try:
        custom_status = discord.CustomActivity(
            name="/help • https://discord.gg/2yJEmys3by"
        )
        await bot.change_presence(
            activity=custom_status,
            status=discord.Status.online,
        )
    except Exception as exc:
        print(f"❌ Presence error: {exc}")

    print(f"🤖 Koro online as {bot.user} ({len(bot.guilds)} servers)")

    # Guard against Discord gateway reconnects re-running boot tasks.
    if _startup_done:
        return
    _startup_done = True

    _flush_task = asyncio.create_task(_flush_loop())
    _worker_task = asyncio.create_task(_import_worker())

    for guild in bot.guilds:
        await ensure_automatic_memory(guild)


@bot.command()
@commands.is_owner()
async def sync(ctx):
    """Run manually once when slash command definitions change."""
    synced = await bot.tree.sync()
    await ctx.send(f"✔️ Synced {len(synced)} slash commands.")


@bot.event
async def on_guild_join(guild: discord.Guild):
    await ensure_automatic_memory(guild)


@bot.event
async def on_guild_channel_create(channel):
    if isinstance(channel, (discord.TextChannel, discord.VoiceChannel, discord.ForumChannel)):
        if memory.is_guild_enabled(channel.guild.id) and eligible_for_memory(channel):
            enqueue_channel(channel)


@bot.event
async def on_guild_channel_update(before, after):
    if not isinstance(after, (discord.TextChannel, discord.VoiceChannel, discord.ForumChannel)):
        return
    if not memory.is_guild_enabled(after.guild.id):
        return
    # Queue automatically only when Koro newly gains view + history access.
    if not can_bot_read_history(before) and can_bot_read_history(after):
        if eligible_for_memory(after):
            enqueue_channel(after)
            if isinstance(after, (discord.TextChannel, discord.ForumChannel)):
                for thread in after.threads:
                    enqueue_channel(thread)


@bot.event
async def on_guild_role_update(before: discord.Role, after: discord.Role):
    guild = after.guild
    if guild.me is None or after not in guild.me.roles:
        return
    if not memory.is_guild_enabled(guild.id):
        return

    gained_view = not before.permissions.view_channel and after.permissions.view_channel
    gained_history = (
        not before.permissions.read_message_history
        and after.permissions.read_message_history
    )
    gained_admin = not before.permissions.administrator and after.permissions.administrator

    if gained_view or gained_history or gained_admin:
        enqueue_guild(guild)


@bot.event
async def on_thread_create(thread: discord.Thread):
    if memory.is_guild_enabled(thread.guild.id) and eligible_for_memory(thread):
        enqueue_channel(thread)


@bot.event
async def on_thread_join(thread: discord.Thread):
    if memory.is_guild_enabled(thread.guild.id) and eligible_for_memory(thread):
        enqueue_channel(thread)


@bot.event
async def on_thread_update(before: discord.Thread, after: discord.Thread):
    if not memory.is_guild_enabled(after.guild.id):
        return
    if not can_bot_read_history(before) and can_bot_read_history(after):
        if eligible_for_memory(after):
            enqueue_channel(after)


# =========================
# AI COMMANDS
# =========================

@bot.command()
async def chat(ctx, *, message=None):
    if not message:
        await ctx.send("Enter something before chatting bruh🥀💔.")
        return

    try:
        async with ctx.typing():
            memory_context = None

            if ctx.guild is not None and memory.is_guild_enabled(ctx.guild.id):
                allowed_channels = await asyncio.to_thread(
                    get_searchable_channels,
                    ctx.guild,
                    ctx.author,
                )

                results = await asyncio.to_thread(
                    memory.search_messages,
                    ctx.guild.id,
                    message,
                    allowed_channels,
                    8,
                )

                if results:
                    memory_lines = []
                    for row in results:
                        cid = int(row["channel_id"])
                        channel = ctx.guild.get_channel_or_thread(cid)
                        if channel is not None:
                            channel_name = f"#{channel.name}"
                        else:
                            name = await asyncio.to_thread(memory.get_channel_name, cid)
                            channel_name = f"#{name}"
                        memory_lines.append(
                            f"[{channel_name}] {row['author_name']}: "
                            f"{row['content'][:500]}"
                        )
                    memory_context = "\n".join(memory_lines)

            reply = await asyncio.to_thread(
                ask_friend,
                message,
                memory_context,
            )

            if len(reply) <= 2000:
                await ctx.send(reply)
            else:
                for i in range(0, len(reply), 2000):
                    await ctx.send(reply[i:i + 2000])

    except discord.Forbidden:
        print("CHAT ERROR: Missing channel permissions.")
    except Exception as e:
        print("CHAT ERROR:", e)
        try:
            await ctx.send("AI BRAINCELL FRIED. Please try again later.")
        except discord.Forbidden:
            print("Could not send the chat error message.")


@bot.tree.command(name="mode", description="Change Koro's personality")
@app_commands.describe(mode="normal, brainrot, socrates or random")
async def mode(interaction: discord.Interaction, mode: str):
    mode = mode.lower()
    if set_mode(mode):
        if mode == "random":
            await interaction.response.send_message("🎲 Koro is now random again.")
        else:
            await interaction.response.send_message(
                f"🔄 Koro changed to **{mode.upper()} MODE**."
            )
    else:
        await interaction.response.send_message("❌ Invalid mode.")


@bot.tree.command(name="status", description="Show Koro's current mode")
async def status(interaction: discord.Interaction):
    current = get_mode()
    if current == "random":
        text = (
            "🎲 Current mode: **RANDOM**\n"
            "10% Normal / 45% Brainrot / 45% Socrates"
        )
    else:
        text = f"🎭 Current mode: **{current.upper()} MODE**"
    await interaction.response.send_message(text)


# =========================
# INFORMATION
# =========================

@bot.tree.command(name="help", description="Show Koro commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🤖 Koro Commands",
        description="Here are Koro's commands:",
        color=discord.Color.blue(),
    )
    embed.add_field(name="AI", value="!chat\n/mode\n/status", inline=False)
    embed.add_field(name="Info", value="/help\n/about\n/invite", inline=False)
    embed.add_field(name="Utility", value="/ping\n/uptime", inline=False)
    embed.add_field(
        name="User & Server",
        value="/userinfo\n/server\n/membercount",
        inline=False,
    )
    embed.add_field(name="Fun", value="/coinflip\n/dice\n/joke", inline=False)
    embed.add_field(name="Support", value="/support\n/feedback", inline=False)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="about", description="About Koro")
async def about(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🤖 Koro",
        description="An AI-powered Discord bot.",
        color=discord.Color.purple(),
    )
    embed.add_field(name="AI Model", value="Cohere North Mini Code", inline=False)
    embed.add_field(name="Developer", value="@thepixelriftx", inline=False)
    embed.add_field(name="GitHub", value=GITHUB, inline=False)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="invite", description="Invite Koro to your server")
async def invite(interaction: discord.Interaction):
    invite_link = (
        "https://discord.com/oauth2/authorize"
        "?client_id=1368858230993719308"
        "&permissions=68608"
        "&integration_type=0"
        "&scope=bot"
    )
    embed = discord.Embed(
        title="🤖 Invite Koro",
        description=(
            "Add Koro to your Discord server:\n\n"
            f"[Click here to invite Koro]({invite_link})"
        ),
        color=discord.Color.blue(),
    )
    await interaction.response.send_message(embed=embed)


# =========================
# UTILITY
# =========================

@bot.tree.command(name="ping", description="Check latency")
async def ping(interaction: discord.Interaction):
    latency = round(bot.latency * 1000)
    await interaction.response.send_message(f"🏓 Pong! `{latency}ms`")


@bot.tree.command(name="uptime", description="Show Koro uptime")
async def uptime(interaction: discord.Interaction):
    seconds = int(time.time() - start_time)
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    await interaction.response.send_message(f"⏱ Online for **{hours}h {minutes}m**")


# =========================
# USER / SERVER
# =========================

@bot.tree.command(name="userinfo", description="Show user information")
@app_commands.describe(user="User to check")
async def userinfo(
    interaction: discord.Interaction,
    user: discord.Member = None,
):
    user = user or interaction.user
    embed = discord.Embed(title=f"👤 {user.name}", color=discord.Color.green())
    embed.set_thumbnail(url=user.display_avatar.url)
    embed.add_field(name="ID", value=user.id)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="server", description="Show server information")
async def server(interaction: discord.Interaction):
    guild = interaction.guild
    owner = guild.owner
    if owner is None and guild.owner_id is not None:
        try:
            owner = await guild.fetch_owner()
        except discord.HTTPException:
            owner = None

    embed = discord.Embed(title=f"🏠 {guild.name}", color=discord.Color.orange())
    embed.add_field(name="Members", value=guild.member_count)
    embed.add_field(name="Owner", value=owner if owner is not None else "Unknown")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="membercount", description="Show member count")
async def membercount(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"👥 Members: **{interaction.guild.member_count}**"
    )


# =========================
# FUN
# =========================

@bot.tree.command(name="coinflip", description="Flip a coin")
async def coinflip(interaction: discord.Interaction):
    await interaction.response.send_message(random.choice(["🪙 Heads!", "🪙 Tails!"]))


@bot.tree.command(name="dice", description="Roll a dice")
async def dice(interaction: discord.Interaction):
    await interaction.response.send_message(f"🎲 You rolled **{random.randint(1, 6)}**")


@bot.tree.command(name="joke", description="Tell a joke")
async def joke(interaction: discord.Interaction):
    jokes = ["404 joke not found."]
    await interaction.response.send_message(random.choice(jokes))


# =========================
# SUPPORT
# =========================

@bot.tree.command(name="support", description="Get Koro support")
async def support(interaction: discord.Interaction):
    await interaction.response.send_message(f"🛠 Koro Support\n\nGitHub:\n{GITHUB}")


@bot.tree.command(name="feedback", description="Send feedback")
async def feedback(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"💡 Submit feedback here:\n{GITHUB}/issues"
    )


# =========================
# START KORO
# =========================

bot.run(TOKEN)
