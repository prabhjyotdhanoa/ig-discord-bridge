# Instagram group chat <-> Discord bridge

## Read this first
- Instagram's official API does **not** support group chats. This uses an unofficial
  library (instagrapi), which breaks Instagram's terms. Your account can be hit with
  security checks, limits or a ban. Don't use an account you can't afford to lose.
- Tell the group chat that messages are being copied to Discord.
- Messages from Discord are sent **by your account**, prefixed with the sender's name.
- It only works while the program is running.

## 1. Install
Needs Python 3.10 or newer. In this folder:

    pip install -r requirements.txt

## 2. Make the Discord bot
1. Go to https://discord.com/developers/applications and click **New Application**.
2. **Bot** tab: turn on **Message Content Intent**, then **Reset Token** and copy it.
3. **OAuth2 > URL Generator**: tick scope `bot`, then permissions **View Channels**,
   **Send Messages**, **Read Message History**, **Add Reactions**. Open the generated
   link and add the bot to your server. For a private channel, also give the bot access.
4. In Discord: **Settings > Advanced > Developer Mode** on. Right-click the channel >
   **Copy Channel ID**. Right-click your friend (and yourself) > **Copy User ID**.

## 3. Configure
Copy `.env.example` to `.env` and fill in the token, channel ID, user IDs and your
Instagram login.

## 4. Find the group chat ID

    python bridge.py --list-chats

Paste the long number next to your group into `IG_THREAD_ID`.

## 5. Run

    python bridge.py

The channel shows "Bridge connected". Send a test message each way.
A check mark means Instagram accepted it; a cross means it failed (see the terminal).

## Troubleshooting
- **Login fails / challenge required:** open the Instagram app and approve the login.
  Run the bridge from your usual home network. Or set `IG_SESSIONID`: log in to
  instagram.com in a browser, open developer tools > Application (Storage) > Cookies,
  and copy the `sessionid` value. Treat it like a password.
- **Saved login stopped working:** delete `session.json` and start again.
- **Privileged intents error:** Message Content Intent is off (step 2).
- **Missing Access / Missing Permissions:** the bot can't use that channel.

## What gets copied
- Instagram to Discord: text, replies, links, shared posts and reels, photo/video/voice
  links (these links expire). View-once media is not copied. Reactions are not synced.
- Discord to Instagram: text, JPG/PNG/WEBP photos, links to other files (these expire),
  sticker names. Edits and deletes are not synced.
- New messages arrive after about 25-45 seconds. After a long outage in a busy chat,
  only the latest 100 messages are recovered.
