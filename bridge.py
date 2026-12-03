"""Two-way bridge between one Instagram group chat and one Discord channel.

  python bridge.py --list-chats   show your Instagram chats and their IDs
  python bridge.py                run the bridge
"""
import asyncio
import json
import logging
import os
import random
import sys
import tempfile
import threading
import time
from pathlib import Path

import discord
from dotenv import load_dotenv
from instagrapi import Client
from instagrapi import exceptions as ig_errors

HERE = Path(__file__).resolve().parent
SESSION_FILE = HERE / "session.json"
STATE_FILE = HERE / "state.json"
IG_LIMIT = 900        # characters per Instagram message
DISCORD_LIMIT = 2000  # characters per Discord message
PHOTO_TYPES = {".jpg", ".jpeg", ".png", ".webp"}

# Instagram wants a human to look at the account: stop rather than keep retrying.
STOP_ERRORS = (
    ig_errors.ChallengeError,
    ig_errors.CaptchaChallengeRequired,
    ig_errors.LoginRequired,
    ig_errors.ClientLoginRequired,
    ig_errors.TwoFactorRequired,
    ig_errors.BadPassword,
    ig_errors.FeedbackRequired,
    ig_errors.SentryBlock,
)
SLOW_DOWN_ERRORS = (
    ig_errors.PleaseWaitFewMinutes,
    ig_errors.RateLimitError,
    ig_errors.ClientThrottledError,
)

log = logging.getLogger("bridge")


def env(name, required=True):
    value = os.getenv(name, "").strip()
    if required and not value:
        sys.exit(f"Missing {name} in your .env file (see README).")
    return value


def instagram_login():
    cl = Client()
    cl.delay_range = [0.5, 1]  # short human-like pause before requests
    if SESSION_FILE.exists():
        # Reuse the saved session; logging in fresh every start looks suspicious.
        cl.load_settings(SESSION_FILE)
    if not cl.user_id:
        session_id = env("IG_SESSIONID", required=False)
        if session_id:
            cl.login_by_sessionid(session_id)
        else:
            code = input("2FA code (press Enter if you don't use 2FA): ").strip()
            cl.login(env("IG_USERNAME"), env("IG_PASSWORD"), verification_code=code)
    cl.dump_settings(SESSION_FILE)
    SESSION_FILE.chmod(0o600)
    return cl


def split_text(text, limit):
    parts = []
    while len(text) > limit:
        cut = max(text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


def describe(msg):
    """Turn an Instagram message into text for Discord. None means skip it."""
    if msg.item_type == "action_log":  # "X liked a message", "X added Y", etc.
        return None
    lines = []
    if msg.reply and msg.reply.text:
        lines.append("> " + " ".join(msg.reply.text.split())[:150])
    if msg.text:
        lines.append(msg.text)
    if msg.link and msg.link.text and msg.link.text != msg.text:
        lines.append(msg.link.text)

    media = msg.media
    if msg.visual_media:
        # Disappearing photos and videos are deliberately not copied.
        lines.append("[sent a view-once/replay photo or video, open Instagram to see it]")
    elif media:
        url = media.audio_url or media.video_url or media.thumbnail_url
        if url:
            lines.append(str(url))
    for post in (msg.media_share, msg.clip):
        if post and post.code:
            lines.append(f"https://www.instagram.com/p/{post.code}/")
    for xma in [msg.xma_share, *(msg.generic_xma or [])]:
        if xma and xma.video_url:
            lines.append(str(xma.video_url))
    if msg.animated_media:
        url = (msg.animated_media.get("images", {}).get("fixed_height", {}) or {}).get("url")
        if url:
            lines.append(url)

    if not lines or (len(lines) == 1 and lines[0].startswith("> ")):
        lines.append(f"[{(msg.item_type or 'unsupported message').replace('_', ' ')}: open Instagram to see it]")
    return "\n".join(dict.fromkeys(lines))


class Bridge(discord.Client):
    def __init__(self, ig, thread_id, channel_id, allowed_ids, poll_seconds):
        intents = discord.Intents.default()
        intents.message_content = True
        # Never let text from Instagram ping anyone on Discord.
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.ig = ig
        self.thread_id = thread_id
        self.channel_id = channel_id
        self.allowed_ids = allowed_ids
        self.poll_seconds = poll_seconds
        self.ig_lock = asyncio.Lock()    # instagrapi is not thread-safe
        self.send_lock = asyncio.Lock()  # keeps outgoing messages in order
        self.ig_stopped = False
        self.names = {}
        self.wake = asyncio.Event()  # set when Instagram pushes a new message
        state = {}
        if STATE_FILE.exists():
            state = json.loads(STATE_FILE.read_text())
        if state.get("thread_id") != thread_id:
            state = {}
        self.first_run = not state
        self.seen = dict.fromkeys(state.get("seen", []))  # ordered set

    def remember(self, message_id):
        self.seen[str(message_id)] = None
        while len(self.seen) > 1000:
            del self.seen[next(iter(self.seen))]

    def save_state(self):
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"thread_id": self.thread_id, "seen": list(self.seen)}))
        tmp.replace(STATE_FILE)

    async def ig_call(self, func, *args, **kwargs):
        async with self.ig_lock:
            return await asyncio.to_thread(func, *args, **kwargs)

    async def setup_hook(self):
        self.poller = asyncio.create_task(self.poll_instagram())

    async def on_ready(self):
        log.info("Connected to Discord as %s", self.user)

    # ---------- Instant notifications ----------

    def sync_state(self):
        self.ig.direct_threads(amount=1)
        return self.ig.last_json["seq_id"], self.ig.last_json["snapshot_at_ms"]

    def listen(self, loop):
        """Runs in its own thread and wakes the poller when a message arrives."""

        def on_message(payload):
            event = payload.get("message") if isinstance(payload, dict) else None
            if (
                isinstance(event, dict)
                and str(event.get("thread_id")) == self.thread_id
                and "/items/" in str(event.get("path"))
                and event.get("op") == "add"
            ):
                log.info("Instagram pushed a new message")
                loop.call_soon_threadsafe(self.wake.set)

        retry = 5
        while not self.ig_stopped and not loop.is_closed():
            realtime = None
            started = time.monotonic()
            try:
                realtime = self.ig.realtime_client()
                realtime.on("message", on_message)
                realtime.connect()
                seq_id, snapshot = asyncio.run_coroutine_threadsafe(
                    self.ig_call(self.sync_state), loop
                ).result()
                realtime.iris_subscribe(seq_id, snapshot)
                realtime.transport.sock.settimeout(10)
                log.info("Instant notifications connected")
                last_ping = last_packet = time.monotonic()
                while not self.ig_stopped:
                    try:
                        realtime.read_once()
                        last_packet = time.monotonic()
                    except TimeoutError:
                        pass
                    now = time.monotonic()
                    if now - last_packet > 90:
                        raise ConnectionError("connection went quiet")
                    if now - last_ping >= 20:
                        realtime.transport.send(b"\xc0\x00")  # MQTT ping
                        last_ping = now
            except STOP_ERRORS as error:
                log.warning("Instant notifications off (%s); using timed checks", type(error).__name__)
                return
            except Exception as error:
                if time.monotonic() - started > 120:
                    retry = 5
                log.warning(
                    "Instant notifications unavailable (%r). Timed checks continue; retrying in %ds",
                    error, retry,
                )
            finally:
                if realtime is not None:
                    try:
                        realtime.disconnect()
                    except Exception:
                        pass
            time.sleep(retry)
            retry = min(retry * 2, 600)

    # ---------- Instagram -> Discord ----------

    async def poll_once(self, channel):
        thread = await self.ig_call(self.ig.direct_thread, self.thread_id, 20)
        messages = thread.messages
        # A busy chat can outrun one page, so look further back.
        if not self.first_run and messages and all(str(m.id) not in self.seen for m in messages):
            thread = await self.ig_call(self.ig.direct_thread, self.thread_id, 100)
            messages = thread.messages
        for user in [*thread.users, *thread.left_users]:
            self.names[str(user.pk)] = user.username or user.full_name
        self.names[str(self.ig.user_id)] = self.ig.username or "me"

        if self.first_run:  # don't dump old history into the channel
            for msg in sorted(messages, key=lambda m: m.timestamp):
                self.remember(msg.id)
            self.first_run = False
            await channel.send("✅ Bridge connected. New Instagram messages will appear here.")
            self.save_state()
            log.info("Bridge connected")
            return

        new = sum(str(m.id) not in self.seen for m in messages)
        log.info("Checked Instagram: %d messages fetched, %d new", len(messages), new)

        for msg in sorted(messages, key=lambda m: m.timestamp):
            if str(msg.id) in self.seen:
                continue
            body = describe(msg)
            if body is not None:
                name = self.names.get(str(msg.user_id), "someone")
                text = f"**{discord.utils.escape_markdown(name)}**: {body}"
                for part in split_text(text, DISCORD_LIMIT):
                    await channel.send(part)
            self.remember(msg.id)
            self.save_state()

    async def poll_instagram(self):
        await self.wait_until_ready()
        try:
            channel = await self.fetch_channel(self.channel_id)
        except Exception:
            log.exception(
                "Cannot open Discord channel %s. Check DISCORD_CHANNEL_ID and the "
                "bot's permissions, then restart.", self.channel_id
            )
            return
        log.info("Posting to #%s. Checking Instagram...", getattr(channel, "name", channel.id))
        failures = 0
        threading.Thread(target=self.listen, args=(asyncio.get_running_loop(),), daemon=True).start()
        while not self.is_closed():
            wait = self.poll_seconds * random.uniform(0.8, 1.4)
            healthy = False
            self.wake.clear()
            try:
                await self.poll_once(channel)
                failures = 0
                healthy = True
            except STOP_ERRORS as error:
                await self.stop_instagram(channel, error)
                return
            except SLOW_DOWN_ERRORS:
                log.warning("Instagram says slow down; pausing 15 minutes")
                wait = 15 * 60
            except Exception:
                failures += 1
                log.exception("Polling failed (%d in a row)", failures)
                wait = min(self.poll_seconds * 2 ** failures, 15 * 60)
            if self.ig_stopped:
                return
            if not healthy:  # back off fully after errors, even if messages arrive
                await asyncio.sleep(wait)
                continue
            await asyncio.sleep(2)  # group bursts of messages into one fetch
            try:
                await asyncio.wait_for(self.wake.wait(), wait)
            except TimeoutError:
                pass

    async def stop_instagram(self, channel, error):
        if self.ig_stopped:
            return
        self.ig_stopped = True
        log.error("Instagram stopped the bridge: %r", error)
        await channel.send(
            f"⚠️ Bridge paused: Instagram returned `{type(error).__name__}`. "
            "The owner should open Instagram, clear any security prompt, then restart the bot."
        )

    # ---------- Discord -> Instagram ----------

    async def on_message(self, message):
        if message.channel.id != self.channel_id or message.author.bot or message.webhook_id:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if self.allowed_ids and message.author.id not in self.allowed_ids:
            return
        async with self.send_lock:
            if self.ig_stopped:
                await message.add_reaction("❌")
                return
            try:
                await self.forward_to_instagram(message)
                await message.add_reaction("✅")
            except STOP_ERRORS as error:
                await message.add_reaction("❌")
                await self.stop_instagram(message.channel, error)
            except Exception:
                log.exception("Could not send to Instagram")
                await message.add_reaction("❌")
            await asyncio.sleep(random.uniform(2, 4))  # pace outgoing messages

    async def send_and_remember(self, func, *args):
        # Holding the lock until the ID is saved stops the poller echoing it back.
        async with self.ig_lock:
            sent = await asyncio.to_thread(func, *args, thread_ids=[int(self.thread_id)])
            self.remember(sent.id)
            self.save_state()

    async def forward_to_instagram(self, message):
        name = message.author.display_name
        text = message.clean_content.strip()
        photos, links = [], []
        for item in message.attachments:
            if Path(item.filename).suffix.lower() in PHOTO_TYPES:
                photos.append(item)
            else:
                links.append(item.url)
        links += [f"[sticker: {s.name}]" for s in message.stickers]
        body = "\n".join(filter(None, [text, *links]))
        if not body and photos:
            body = "sent a photo"
        if not body:
            raise ValueError("Nothing in this message can be sent to Instagram")

        for part in split_text(body, IG_LIMIT):
            await self.send_and_remember(self.send_text, f"{name}: {part}")
        with tempfile.TemporaryDirectory() as folder:
            for index, item in enumerate(photos):
                path = Path(folder) / f"{index}{Path(item.filename).suffix.lower()}"
                await item.save(path)
                await self.send_and_remember(self.send_photo, path)

    def send_text(self, text, thread_ids):
        return self.ig.direct_send(text, thread_ids=thread_ids)

    def send_photo(self, path, thread_ids):
        return self.ig.direct_send_photo(path, thread_ids=thread_ids)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_dotenv(HERE / ".env")

    if "--list-chats" in sys.argv:
        for t in instagram_login().direct_threads(amount=20):
            title = t.thread_title or ", ".join(u.username or "?" for u in t.users)
            print(f"{t.id}  {'group' if t.is_group else 'dm   '}  {title}")
        return

    token = env("DISCORD_TOKEN")
    channel_id = int(env("DISCORD_CHANNEL_ID"))
    thread_id = env("IG_THREAD_ID")
    allowed = {int(x) for x in env("ALLOWED_DISCORD_IDS", required=False).split(",") if x.strip()}
    poll = max(15, int(env("POLL_SECONDS", required=False) or 30))
    bridge = Bridge(instagram_login(), thread_id, channel_id, allowed, poll)
    bridge.run(token, log_handler=None)


if __name__ == "__main__":
    main()
