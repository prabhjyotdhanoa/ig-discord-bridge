"""Two-way bridge between one Instagram group chat and one Discord channel.

  python bridge.py --list-chats   show your Instagram chats and their IDs
  python bridge.py                run the bridge
"""
import asyncio
import io
import json
import logging
import mimetypes
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import aiohttp
import discord
from dotenv import load_dotenv
from instagrapi import Client
from instagrapi import exceptions as ig_errors

HERE = Path(__file__).resolve().parent
SESSION_FILE = HERE / "session.json"
STATE_FILE = HERE / "state.json"
EMOJI_MAP_FILE = HERE / "emoji_map.json"
IG_LIMIT = 900        # characters per Instagram message
DISCORD_LIMIT = 2000  # characters per Discord message
FALLBACK_UPLOAD_LIMIT = 10 * 1024 * 1024   # Discord upload size if the server's is unknown
MAX_DOWNLOAD = 100 * 1024 * 1024           # biggest Discord file we will convert for Instagram
MAX_EMOJI_IMAGES = 5                       # custom emoji sent as images per Discord message
KEEP = 1000                                # messages remembered in state.json
VS16 = "️"

IMAGE_EXT = {".jpg", ".jpeg", ".jfif", ".png", ".apng", ".webp", ".gif", ".bmp",
             ".tif", ".tiff", ".heic", ".heif", ".avif"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".wmv", ".flv",
             ".3gp", ".mpg", ".mpeg", ".ogv"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac",
             ".wma", ".amr", ".aiff", ".aif"}
INSTAGRAM_PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp"}  # sent to Instagram unchanged
EMOJI_RE = re.compile(r"<(a?):(\w{2,32}):(\d{15,25})>")
IMAGE_URL_RE = re.compile(r"\.(jpe?g|png|webp|gif)$", re.I)
POST_URL_RE = re.compile(r"instagram\.com/(?:[\w.]+/)?(?:p|reel|reels|tv)/", re.I)

Post = namedtuple("Post", "permalink video thumb caption user lookup")
Job = namedtuple("Job", "url name content_type flatten waveform")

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


def logged_out(error):
    """Instagram ended our login session (expired cookie, logged out elsewhere)."""
    return "user_has_logged_out" in str(error) or "login_required" in str(error)


def env(name, required=True):
    value = os.getenv(name, "").strip()
    if required and not value:
        sys.exit(f"Missing {name} in your .env file (see README).")
    return value


def instagram_login():
    cl = Client()
    cl.delay_range = [0.1, 0.3]  # tiny pause before each request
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


def trim(mapping, size=KEEP):
    while len(mapping) > size:
        del mapping[next(iter(mapping))]


# ---------------------------------------------------------------- file conversion

def ffmpeg_path():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def run_ffmpeg(*args):
    exe = ffmpeg_path()
    if not exe:
        raise RuntimeError("ffmpeg is missing. Run: pip install imageio-ffmpeg")
    result = subprocess.run(
        [exe, "-y", "-loglevel", "error", *map(str, args)], capture_output=True, timeout=300
    )
    if result.returncode:
        raise RuntimeError("ffmpeg failed: " + result.stderr.decode(errors="replace")[-300:])


def classify(ext, content_type=""):
    """image / video / audio, or None for files Instagram can't take."""
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    major = (content_type or "").split("/")[0].lower()
    return major if major in ("image", "video", "audio") else None


def is_animated(path):
    try:
        from PIL import Image
        with Image.open(path) as im:
            return getattr(im, "n_frames", 1) > 1
    except Exception:
        return False


def flatten_to_jpeg(src, dst, min_side=0):
    """Save any image as a JPEG, putting transparent areas on white."""
    from PIL import Image
    with Image.open(src) as im:
        im = im.convert("RGBA")
        if min_side and max(im.size) < min_side:
            scale = min_side / max(im.size)
            im = im.resize((round(im.width * scale), round(im.height * scale)), Image.LANCZOS)
        flat = Image.new("RGB", im.size, "white")
        flat.paste(im, mask=im.getchannel("A"))
        flat.save(dst, "JPEG", quality=92)


def animated_to_gif(src, dst):
    """ffmpeg can't read animated WebP, so unpack the frames with Pillow."""
    from PIL import Image, ImageSequence
    frames, durations = [], []
    with Image.open(src) as im:
        for frame in ImageSequence.Iterator(im):
            rgba = frame.convert("RGBA")
            flat = Image.new("RGB", rgba.size, "white")
            flat.paste(rgba, mask=rgba.getchannel("A"))
            frames.append(flat)
            durations.append(frame.info.get("duration", 100) or 100)
    frames[0].save(dst, save_all=True, append_images=frames[1:], duration=durations, loop=0)


def prepare_for_instagram(path, folder, content_type="", flatten=False):
    """Convert a file into something Instagram accepts.

    Returns (kind, path) where kind is photo, video or voice, or (None, path).
    """
    path = Path(path)
    kind = classify(path.suffix.lower(), content_type)
    out = Path(folder) / f"{path.stem}-converted"
    if kind == "image":
        ext = path.suffix.lower()
        if ext in (".gif", ".apng") or is_animated(path):
            kind = "video"  # animated images become short looping-free videos
        elif flatten or ext not in INSTAGRAM_PHOTO_EXT:
            target = out.with_suffix(".jpg")
            try:
                flatten_to_jpeg(path, target, min_side=512 if flatten else 0)
            except Exception:
                run_ffmpeg("-i", path, "-frames:v", "1", target)
            return "photo", target
        else:
            return "photo", path
    if kind == "video":
        target = out.with_suffix(".mp4")
        source = path
        if path.suffix.lower() == ".webp":
            source = out.with_suffix(".gif")
            animated_to_gif(path, source)
        run_ffmpeg(
            "-i", source,
            "-vf", "scale='trunc(min(720,iw)/2)*2':-2,format=yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", target,
        )
        return "video", target
    if kind == "audio":
        target = out.with_suffix(".m4a")
        run_ffmpeg("-i", path, "-vn", "-c:a", "aac", "-b:a", "96k", target)
        return "voice", target
    return None, path


def waveform_70(raw):
    """Discord voice-message waveform (bytes) -> the 70 values Instagram draws."""
    if not raw:
        return None
    n = len(raw)
    return [round(max(raw[int(i * n / 70)], 25) / 255, 3) for i in range(70)]


# ---------------------------------------------------------------- Instagram message -> parts

def pick_image_url(images):
    if not isinstance(images, dict):
        return None
    for key in ("fixed_height", "downsized", "original", "fixed_width"):
        entry = images.get(key)
        if isinstance(entry, dict) and entry.get("url"):
            return entry["url"]
    for entry in images.values():
        if isinstance(entry, dict) and entry.get("url"):
            return entry["url"]
    return None


def find_image_url(node, depth=0):
    """Best-effort search for a picture URL inside a payload we don't fully know."""
    if depth > 6:
        return None
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, str) and value.startswith("http") and (
                key == "preview_url" or IMAGE_URL_RE.search(value.split("?")[0])
            ):
                return value
        node = list(node.values())
    if isinstance(node, list):
        for value in node:
            found = find_image_url(value, depth + 1)
            if found:
                return found
    return None


def media_thumb(media):
    if media.thumbnail_url:
        return str(media.thumbnail_url)
    try:
        return str(media.image_versions2.candidates[0].url)
    except Exception:
        pass
    try:
        return str(media.resources[0].thumbnail_url)
    except Exception:
        return None


def post_from_media(media):
    kind = "reel" if media.product_type == "clips" else "p"
    return Post(
        permalink=f"https://www.instagram.com/{kind}/{media.code}/",
        video=str(media.video_url) if media.video_url else None,
        thumb=media_thumb(media),
        caption=(media.caption_text or "").strip(),
        user=media.user.username if media.user else None,
        lookup=False,
    )


def ig_parts(msg):
    """Split an Instagram message into text lines, files to copy and shared posts.

    Returns None for messages that should be skipped.
    """
    if msg.item_type == "action_log":  # "X liked a message", "X added Y", etc.
        return None
    lines, media, posts = [], [], []
    if msg.reply and msg.reply.text:
        lines.append("> " + " ".join(msg.reply.text.split())[:150])
    if msg.text:
        lines.append(msg.text)
    if msg.link and msg.link.text and msg.link.text != msg.text:
        lines.append(msg.link.text)
    if msg.item_type == "like" and not msg.text:
        lines.append("❤️")

    if msg.visual_media:
        # Disappearing photos and videos are deliberately not copied.
        lines.append("[sent a view-once/replay photo or video, open Instagram to see it]")
    elif msg.media:
        m = msg.media
        if m.audio_url:
            media.append((str(m.audio_url), "voice"))
        elif m.video_url:
            media.append((str(m.video_url), "video"))
        elif m.thumbnail_url:
            media.append((str(m.thumbnail_url), "image"))

    if msg.animated_media:  # GIFs and stickers from the sticker/GIF picker
        url = pick_image_url(msg.animated_media.get("images")) or find_image_url(msg.animated_media)
        if url:
            media.append((url, "sticker"))

    for shared in (msg.clip, msg.media_share):
        if shared and shared.code:
            posts.append(post_from_media(shared))

    xmas = [x for x in [msg.xma_share, *(msg.generic_xma or [])] if x]
    for xma in xmas:
        target = str(xma.video_url or "")
        if POST_URL_RE.search(target):
            posts.append(Post(target, None, xma.preview_url or None, (xma.title or "").strip(), None, True))
        elif xma.preview_url:
            media.append((xma.preview_url, "sticker" if not target else "image"))
            if target:
                lines.append(target)
        elif target:
            lines.append(target)
    if not xmas and msg.raw_xma:  # cutout/AI stickers and other shapes we can't parse
        url = find_image_url(msg.raw_xma)
        if url:
            media.append((url, "sticker"))

    if not lines and not media and not posts:
        lines.append(f"[{(msg.item_type or 'unsupported message').replace('_', ' ')}: open Instagram to see it]")
    return SimpleNamespace(lines=lines, media=media, posts=posts)


def guess_ext(url, content_type, kind):
    ext = Path(urlparse(url).path).suffix.lower()
    if ext not in IMAGE_EXT | VIDEO_EXT | AUDIO_EXT:
        ext = mimetypes.guess_extension((content_type or "").split(";")[0].strip()) or ""
    if kind == "voice" and ext not in (".mp3", ".ogg", ".wav"):
        ext = ".m4a"  # Instagram sends AAC audio; .m4a gets an audio player on Discord
    if ext in ("", ".jpe", ".bin"):
        ext = {"image": ".jpg", "video": ".mp4", "voice": ".m4a", "sticker": ".gif"}.get(kind, ".bin")
    return ext


def load_emoji_map():
    """emoji_map.json lets you choose which emoji match between the two apps."""
    try:
        data = json.loads(EMOJI_MAP_FILE.read_text("utf-8"))
    except FileNotFoundError:
        data = {}
    except Exception as error:
        log.warning("Could not read emoji_map.json (%s); ignoring it", error)
        data = {}
    to_ig = {str(k).lower(): str(v) for k, v in data.get("discord_to_ig", {}).items()}
    to_discord = {str(k).replace(VS16, ""): str(v) for k, v in data.get("ig_to_discord", {}).items()}
    return to_ig, to_discord


def heart_fix(emoji):
    return "❤" if emoji.replace(VS16, "") == "❤" else emoji


def reaction_pairs(msg):
    """The set of 'sender|emoji' reactions currently on an Instagram message."""
    found = set()
    reactions = msg.reactions
    if not reactions:
        return found
    for item in reactions.emojis or []:
        found.add(f"{item.sender_id}|{item.emoji.replace(VS16, '')}")
    for like in reactions.likes or []:
        sender = like.get("sender_id") if isinstance(like, dict) else None
        found.add(f"{sender}|❤")
    return found


class Bridge(discord.Client):
    def __init__(self, ig, thread_id, channel_id, allowed_ids, poll_seconds, default_reaction="❤️", send_gap=0.5):
        intents = discord.Intents.default()
        intents.message_content = True
        # Never let text from Instagram ping anyone on Discord.
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.ig = ig
        self.thread_id = thread_id
        self.channel_id = channel_id
        self.allowed_ids = allowed_ids
        self.poll_seconds = poll_seconds
        self.default_reaction = default_reaction
        self.send_gap = send_gap   # minimum seconds between messages we send to Instagram
        self.last_send = 0.0
        self.map_to_ig, self.map_to_discord = load_emoji_map()
        self.ig_lock = asyncio.Lock()    # instagrapi is not thread-safe
        self.send_lock = asyncio.Lock()  # keeps outgoing messages in order
        self.ig_stopped = False
        self.names = {}
        self.session = None  # downloads only; discord.Client.http is the Discord API client
        self.dc_used = {}  # (discord message, ig emoji) -> emoji we actually added
        self.wake = asyncio.Event()  # set when Instagram pushes a new message
        state = {}
        if STATE_FILE.exists():
            state = json.loads(STATE_FILE.read_text())
        if state.get("thread_id") != thread_id:
            state = {}
        self.first_run = not state
        self.seen = dict.fromkeys(state.get("seen", []))  # ordered set
        self.rx = state.get("rx", {})                      # ig message -> ["sender|emoji", ...]
        self.ig_to_discord = state.get("ig_to_discord", {})  # ig message -> discord message
        self.discord_to_ig = state.get("discord_to_ig", {})  # discord message -> [ig message, type]

    def remember(self, message_id):
        self.seen[str(message_id)] = None
        trim(self.seen)

    def save_state(self):
        for mapping in (self.rx, self.ig_to_discord, self.discord_to_ig):
            trim(mapping)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "thread_id": self.thread_id,
            "seen": list(self.seen),
            "rx": self.rx,
            "ig_to_discord": self.ig_to_discord,
            "discord_to_ig": self.discord_to_ig,
        }))
        tmp.replace(STATE_FILE)

    async def ig_call(self, func, *args, **kwargs):
        async with self.ig_lock:
            return await asyncio.to_thread(func, *args, **kwargs)

    async def setup_hook(self):
        self.session = aiohttp.ClientSession()
        self.poller = asyncio.create_task(self.poll_instagram())

    async def close(self):
        if self.session:
            await self.session.close()
        await super().close()

    async def on_ready(self):
        log.info("Connected to Discord as %s", self.user)

    async def fetch(self, url, limit):
        """Download a URL. Returns (bytes, content_type), or None if over the limit."""
        timeout = aiohttp.ClientTimeout(total=120)
        async with self.session.get(url, timeout=timeout) as response:
            response.raise_for_status()
            if response.content_length and response.content_length > limit:
                return None
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data += chunk
                if len(data) > limit:
                    return None
            return bytes(data), response.headers.get("Content-Type", "")

    # ---------- Instant notifications ----------

    def sync_state(self):
        self.ig.direct_threads(amount=1)
        return self.ig.last_json["seq_id"], self.ig.last_json["snapshot_at_ms"]

    def listen(self, loop):
        """Runs in its own thread and wakes the poller when something happens in the chat."""

        def on_message(payload):
            event = payload.get("message") if isinstance(payload, dict) else None
            if (
                isinstance(event, dict)
                and str(event.get("thread_id")) == self.thread_id
                and "/items/" in str(event.get("path"))  # new messages and reactions
            ):
                log.info("Instagram pushed an update")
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
                if logged_out(error):
                    return  # the main loop reports this and stops the bridge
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

    def upload_limit(self, channel):
        guild = getattr(channel, "guild", None)
        return getattr(guild, "filesize_limit", None) or FALLBACK_UPLOAD_LIMIT

    async def to_discord_file(self, url, kind, limit):
        stem = {"voice": "voice-message", "image": "photo"}.get(kind, kind)
        try:
            got = await self.fetch(url, limit)
        except Exception as error:
            log.warning("Could not download %s: %r", kind, error)
            return None
        if got is None:
            return None
        data, content_type = got
        return discord.File(io.BytesIO(data), filename=stem + guess_ext(url, content_type, kind))

    def resolve_post(self, permalink):
        """Look a shared post up on Instagram to find its video and cover picture."""
        try:
            media = self.ig.media_info(self.ig.media_pk_from_url(permalink))
            return post_from_media(media)
        except STOP_ERRORS:
            raise
        except Exception as error:
            log.warning("Could not look up %s: %r", permalink, error)
            return None

    async def add_post(self, post, files, embeds, lines, limit):
        if post.lookup:
            found = await self.ig_call(self.resolve_post, post.permalink)
            if found:
                post = post._replace(
                    video=found.video, thumb=found.thumb or post.thumb,
                    caption=post.caption or found.caption, user=found.user,
                )
        word = "reel" if post.video or "/reel" in post.permalink else "post"
        lines.append(f"shared a {word}" + (f" by @{post.user}" if post.user else ""))
        if post.caption:
            lines.append("> " + " ".join(post.caption.split())[:200])
        if post.video:
            video = await self.to_discord_file(post.video, "video", limit)
            if video:
                files.append(video)
                lines.append(f"<{post.permalink}>")
                return
        if post.thumb:
            embed = discord.Embed(title=f"Open the {word} on Instagram", url=post.permalink)
            embed.set_image(url=post.thumb)
            embeds.append(embed)
        else:
            lines.append(post.permalink)

    async def post_ig_message(self, channel, msg):
        """Copy one Instagram message to Discord. Returns the first Discord message."""
        parts = ig_parts(msg)
        if parts is None:
            return None
        limit = self.upload_limit(channel)
        lines, files, embeds = list(parts.lines), [], []
        for url, kind in parts.media:
            if len(files) >= 10:
                break
            file = await self.to_discord_file(url, kind, limit)
            if file:
                files.append(file)
            else:
                lines.append(url)  # too big or failed: fall back to the (expiring) link
        for post in parts.posts:
            await self.add_post(post, files, embeds, lines, limit)

        name = discord.utils.escape_markdown(self.names.get(str(msg.user_id), "someone"))
        body = "\n".join(dict.fromkeys(lines))
        chunks = split_text(f"**{name}**: {body}" if body else f"**{name}**:", DISCORD_LIMIT)
        first = None
        for index, chunk in enumerate(chunks):
            last = index == len(chunks) - 1
            sent = await channel.send(chunk, files=files if last and files else None,
                                      embeds=embeds if last and embeds else None)
            first = first or sent
        return first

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
            await self.sync_reactions(channel, messages)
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
            sent = await self.post_ig_message(channel, msg)
            if sent:
                self.ig_to_discord[str(msg.id)] = str(sent.id)
                self.discord_to_ig[str(sent.id)] = [str(msg.id), msg.item_type]
            self.remember(msg.id)
            self.save_state()

        await self.sync_reactions(channel, messages)

    # ---------- Reactions: Instagram -> Discord ----------

    def discord_candidates(self, key):
        """Emoji to try on Discord for an Instagram reaction, best match first."""
        options = []
        mapped = self.map_to_discord.get(key) or self.map_to_discord.get(key.replace(VS16, ""))
        if mapped:
            options.append(discord.PartialEmoji.from_str(mapped))
        plain, styled = key.replace(VS16, ""), key.replace(VS16, "") + VS16
        # Hearts need the emoji-style form; everything else is tried plain first.
        options += [styled, plain] if plain == "❤" else [plain, styled]
        options.append(self.default_reaction)
        unique = []
        for option in options:
            if str(option) not in [str(x) for x in unique]:
                unique.append(option)
        return unique

    async def react_on_discord(self, channel, discord_id, key, remove=False):
        target = channel.get_partial_message(int(discord_id))
        used = self.dc_used.get((str(discord_id), key))
        if remove:
            # Remove whatever we added; never touch the default unless we know we used it.
            candidates = [used] if used else self.discord_candidates(key)[:-1]
        else:
            candidates = self.discord_candidates(key)
        for emoji in candidates:
            try:
                if remove:
                    await target.remove_reaction(emoji, self.user)
                    self.dc_used.pop((str(discord_id), key), None)
                else:
                    await target.add_reaction(emoji)
                    self.dc_used[(str(discord_id), key)] = emoji
                    return
            except discord.HTTPException as error:
                if error.code == 10008:  # message was deleted
                    return

    async def sync_reactions(self, channel, messages):
        changed = False
        for msg in messages:
            mid = str(msg.id)
            now = reaction_pairs(msg)
            if mid not in self.rx:  # first time we see this message: just remember it
                self.rx[mid] = sorted(now)
                changed = True
                continue
            before = set(self.rx[mid])
            if now == before:
                continue
            self.rx[mid] = sorted(now)
            changed = True
            still_there = {pair.split("|", 1)[1] for pair in now}
            target = self.ig_to_discord.get(mid)
            for pair in sorted(now - before):
                sender, key = pair.split("|", 1)
                if target:
                    await self.react_on_discord(channel, target, key)
                else:
                    who = discord.utils.escape_markdown(self.names.get(sender, "someone"))
                    what = " ".join((msg.text or (msg.item_type or "a message").replace("_", " ")).split())[:100]
                    await channel.send(f"**{who}** reacted {key + VS16 if key == '❤' else key} to: > {what}")
            for pair in sorted(before - now):
                key = pair.split("|", 1)[1]
                if target and key not in still_there:
                    await self.react_on_discord(channel, target, key, remove=True)
        if changed:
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
            except Exception as error:
                if logged_out(error):
                    await self.stop_instagram(channel, error, "Instagram logged the account out. "
                                              "Get a fresh sessionid, delete session.json, then restart.")
                    return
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

    async def stop_instagram(self, channel, error, note=None):
        if self.ig_stopped:
            return
        self.ig_stopped = True
        log.error("Instagram stopped the bridge: %r", error)
        await channel.send(
            f"⚠️ Bridge paused: Instagram returned `{type(error).__name__}`. "
            + (note or "The owner should open Instagram, clear any security prompt, then restart the bot.")
        )

    # ---------- Discord -> Instagram ----------

    def allowed(self, user_id):
        return not self.allowed_ids or user_id in self.allowed_ids

    async def on_message(self, message):
        if message.channel.id != self.channel_id or message.author.bot or message.webhook_id:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if not self.allowed(message.author.id):
            return
        async with self.send_lock:
            if self.ig_stopped:
                result = "❌"
            else:
                try:
                    result = "✅" if await self.forward_to_instagram(message) else "⚠️"
                except STOP_ERRORS as error:
                    result = "❌"
                    await self.stop_instagram(message.channel, error)
                except Exception:
                    log.exception("Could not send to Instagram")
                    result = "❌"
        try:  # after the lock is released, so the next message isn't held up
            await message.add_reaction(result)
        except discord.HTTPException:
            pass

    async def pace(self):
        """Keep a small gap between sends, but never delay the first message after a pause."""
        wait = self.send_gap - (time.monotonic() - self.last_send)
        if wait > 0:
            await asyncio.sleep(wait * random.uniform(0.8, 1.2))

    async def send_and_remember(self, func, *args):
        await self.pace()
        # Holding the lock until the ID is saved stops the poller echoing it back.
        async with self.ig_lock:
            sent = await asyncio.to_thread(func, *args, thread_ids=[int(self.thread_id)])
            self.last_send = time.monotonic()
            self.remember(sent.id)
            self.rx.setdefault(str(sent.id), [])
            self.save_state()
            return sent

    async def forward_to_instagram(self, message):
        """Send a Discord message to the group. Returns False if part of it fell back to a link."""
        name = message.author.name  # the account username, not the server nickname
        emojis = {}

        def swap(match):
            emojis.setdefault(match.group(3), (match.group(2), bool(match.group(1))))
            return f":{match.group(2)}:"

        raw = message.clean_content.strip()
        text = EMOJI_RE.sub(swap, raw)
        if emojis and not EMOJI_RE.sub("", raw).strip():
            text = ""  # only emoji: they go out as pictures

        jobs, links = [], []
        for item in message.attachments:
            if classify(Path(item.filename).suffix.lower(), item.content_type or ""):
                jobs.append(Job(item.url, item.filename, item.content_type or "", False,
                                waveform_70(getattr(item, "waveform", None))))
            else:
                links.append(item.url)  # Instagram has no file upload; send the link
        for sticker in message.stickers:
            if sticker.format == discord.StickerFormatType.lottie:
                links.append(f"[sticker: {sticker.name}]")
            else:
                ext = {"apng": ".apng", "gif": ".gif"}.get(sticker.format.name, ".png")
                jobs.append(Job(str(sticker.url), f"sticker{ext}", "", False, None))
        for emoji_id, (emoji_name, animated) in list(emojis.items())[:MAX_EMOJI_IMAGES]:
            ext = "gif" if animated else "png"
            size = 128 if animated else 256
            jobs.append(Job(f"https://cdn.discordapp.com/emojis/{emoji_id}.{ext}?size={size}",
                            f"{emoji_name}.{ext}", "", True, None))

        body = "\n".join(filter(None, [text, *links]))
        if not body and not jobs:
            raise ValueError("Nothing in this message can be sent to Instagram")

        sent_messages = []

        async def push(func, *args):
            sent_messages.append(await self.send_and_remember(func, *args))

        ok, fallback = True, []
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            async def prepare(index, job):
                got = await self.fetch(job.url, MAX_DOWNLOAD)
                if got is None:
                    raise ValueError("file is too big")
                path = Path(folder) / f"{index}{Path(job.name).suffix.lower()}"
                path.write_bytes(got[0])
                kind, converted = await asyncio.to_thread(
                    prepare_for_instagram, path, folder, job.content_type, job.flatten
                )
                if kind is None:
                    raise ValueError("Instagram can't take this file type")
                return kind, converted

            # Start downloading and converting right away, while the text goes out.
            prepared = [asyncio.create_task(prepare(i, job)) for i, job in enumerate(jobs)]
            try:
                if body:
                    for part in split_text(body, IG_LIMIT):
                        await push(self.send_text, f"{name}: {part}")
                else:
                    await push(self.send_text, f"{name}:")
                for job, task in zip(jobs, prepared):
                    try:
                        kind, converted = await task
                        await push(self.send_media, kind, converted, job.waveform)
                    except STOP_ERRORS:
                        raise
                    except Exception:
                        log.exception("Could not send %s to Instagram", job.name)
                        ok = False
                        fallback.append(job.url)
            finally:
                for task in prepared:
                    task.cancel()
                await asyncio.gather(*prepared, return_exceptions=True)
        if fallback:
            await push(self.send_text, f"{name}: " + "\n".join(fallback))

        if sent_messages:
            self.discord_to_ig[str(message.id)] = [str(sent_messages[0].id), sent_messages[0].item_type]
            for sent in sent_messages:
                self.ig_to_discord[str(sent.id)] = str(message.id)
            self.save_state()
        return ok

    def send_text(self, text, thread_ids):
        return self.ig.direct_send(text, thread_ids=thread_ids)

    def send_media(self, kind, path, waveform, thread_ids):
        if kind == "photo":
            return self.ig.direct_send_photo(path, thread_ids=thread_ids)
        if kind == "video":
            return self.ig.direct_send_video(path, thread_ids=thread_ids)
        return self.ig.direct_send_voice(path, thread_ids=thread_ids, waveform=waveform)

    # ---------- Reactions: Discord -> Instagram ----------

    def to_ig_emoji(self, emoji):
        if emoji.is_unicode_emoji():
            return heart_fix(emoji.name)
        return heart_fix(self.map_to_ig.get((emoji.name or "").lower(), self.default_reaction))

    def set_my_reaction(self, ig_id, key, present):
        me = str(self.ig.user_id)
        pairs = [p for p in self.rx.get(ig_id, []) if not p.startswith(me + "|")]
        if present:
            pairs.append(f"{me}|{key.replace(VS16, '')}")
        self.rx[ig_id] = sorted(pairs)
        self.save_state()

    async def handle_reaction(self, payload, adding):
        if payload.channel_id != self.channel_id or payload.user_id == self.user.id:
            return
        if (payload.member and payload.member.bot) or not self.allowed(payload.user_id):
            return
        target = self.discord_to_ig.get(str(payload.message_id))
        if not target or self.ig_stopped:
            return
        ig_id, item_type = target
        item_type = item_type if item_type in ("voice_media", "raven_media") else None
        wanted = self.to_ig_emoji(payload.emoji)
        async with self.send_lock:
            for emoji in dict.fromkeys([wanted, heart_fix(self.default_reaction)]):
                try:
                    func = self.ig.direct_send_reaction if adding else self.ig.direct_delete_reaction
                    await self.ig_call(func, int(self.thread_id), int(ig_id), emoji,
                                       target_item_type=item_type)
                    self.set_my_reaction(ig_id, emoji, adding)
                    return
                except STOP_ERRORS as error:
                    channel = self.get_channel(self.channel_id) or await self.fetch_channel(self.channel_id)
                    await self.stop_instagram(channel, error)
                    return
                except Exception:
                    log.exception("Could not %s reaction %s on Instagram",
                                  "send" if adding else "remove", emoji)
                    if not adding:
                        return

    async def on_raw_reaction_add(self, payload):
        await self.handle_reaction(payload, True)

    async def on_raw_reaction_remove(self, payload):
        await self.handle_reaction(payload, False)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_dotenv(HERE / ".env")

    if "--list-chats" in sys.argv:
        for t in instagram_login().direct_threads(amount=20):
            title = t.thread_title or ", ".join(u.username or "?" for u in t.users)
            print(f"{t.id}  {'group' if t.is_group else 'dm   '}  {title}")
        return

    if not ffmpeg_path():
        log.warning("ffmpeg not found: videos, voice notes and GIFs from Discord can't be "
                    "converted. Run: pip install imageio-ffmpeg")
    token = env("DISCORD_TOKEN")
    channel_id = int(env("DISCORD_CHANNEL_ID"))
    thread_id = env("IG_THREAD_ID")
    allowed = {int(x) for x in env("ALLOWED_DISCORD_IDS", required=False).split(",") if x.strip()}
    poll = max(15, int(env("POLL_SECONDS", required=False) or 30))
    default_reaction = env("DEFAULT_REACTION", required=False) or "❤️"
    send_gap = float(env("SEND_GAP_SECONDS", required=False) or 0.5)
    bridge = Bridge(instagram_login(), thread_id, channel_id, allowed, poll, default_reaction, send_gap)
    bridge.run(token, log_handler=None)


if __name__ == "__main__":
    main()
