# Steam

Three blocks for Home, added one by one, and a game's card for your notes: **Steam** (who you are, and what you are playing now or when you
were last seen), **Recently played** (the last two weeks, a row per game with its hours and the day you last
played it) and **Steam activity** (the achievements you unlocked, newest first, and friends playing now with
the achievements they unlocked in games you both played lately).

It reads only [Valve's official Steam Web API](https://steamcommunity.com/dev/webapi) with your own key. It
reads no web page (no store page, no community page), so it has **no reviews and no screenshots**, and it
makes no model call.

A game's card goes in a note from the `@` menu or from the assistant (*A game's card in a note*, below).

Gluos uses Steam but is not endorsed or certified by Valve. Steam is a trademark of Valve Corporation.

## Connect it (once, about two minutes)

1. Open <https://steamcommunity.com/dev/apikey>, sign in, and make a key. Steam asks for a domain name: any
   text will do (`localhost`). The key is 32 letters and digits. It is yours: keep it private.
2. In Gluos, Settings, Plugins, Steam: paste the key (it is kept as a secret and never shown again) and your
   profile, then turn the plugin on. The profile is your **SteamID64** (17 digits, such as
   `76561198000000001`), or the **custom name** in your profile's address
   (`steamcommunity.com/id/<name>`: write `<name>`, or paste the whole address). A custom name is looked up
   once and kept; change the setting and it starts over for the new account.
3. In Steam, open your profile, Edit Profile, **Privacy Settings**: set **My profile** and **Game details**
   to **Public**. Steam's API shows nothing else of a private profile, and the blocks say so in plain words.
   For the Friends tab, **Friends list** must be public too, and for a friend's achievements, that friend's
   game details.
4. On Home, add the blocks you want: Steam, Recently played, Steam activity.

## What it shows, and what to know

- **Steam**: your avatar and name, and one line: *Playing Path of Exile 2 since 13:40*, *Online*, or *Last
  seen yesterday 21:05* when Steam gives it (it does not always). Steam never says when a game started, so
  *since* is the moment a run first saw that game on, kept while it stays the same game: up to five minutes
  late.
- **Recently played**: Steam's last two weeks, newest first: the game's square icon, its hours in two weeks and the
  day you last played it. The icon is the `img_icon_url` the API gives (a small square picture on Steam's image servers,
  `cdn.cloudflare.steamstatic.com`); a game Steam names none for falls back to its wide store header. That header
  (`/steam/apps/<appid>/header.jpg`) is kept for a card, which has the width for it.
- **Steam activity**, tab **You**: achievements unlocked, newest first, each with its icon, its game, its age
  and the share of all players who have it. Steam has no activity feed: the plugin **finds** an unlock by
  comparing `GetPlayerAchievements` with what it kept of the game. **The first time it sees a game it only
  records what you already had as known**, so a whole library never arrives as news; that first look lists
  only what you unlocked in the last two weeks.
- **Steam activity**, tab **Friends**: friends playing now (each is read from their profile), and their
  achievements, found the same way, **only in games you both played in the last two weeks**. Steam gives
  nothing about the achievements of a game one of you did not play lately, and a friend whose game details
  are private shows only when playing. Friends are looked at a few at a time (see below), so a friend's
  unlock can take up to about an hour to appear.
- Games with no stats (and non-Steam games) have no achievements to show; they are not asked again for a month.

When you save, the page asks Steam who the profile is and says at the head of the Steam group *Connected as*
your persona name, or under the setting at fault what is wrong: a key Steam refuses (or that cannot be one), a
profile name or SteamID64 Steam does not know, or a profile that is private. Steam not answering is said at
the head of the group and blames no setting. The check keeps nothing.

If something is wrong, the block says so, in words: the key was not accepted, the profile name is unknown,
the profile, its game details or its friends list are not public, or Steam is not answering (the block then
keeps what it last read and says how old it is). A key Steam refuses also marks the plugin as failing in
Settings. Nothing in a message holds the key.

## A game's card in a note

Type `@` and the first letters of a game in a note: **Steam** offers your library, the game you played last first,
each with its square icon, its hours and when you last played it. Pick one and its card goes into the note, under your
words. The card has the game's header picture, **hours played · last played**, an **Achievements** meter (how many you
unlocked of how many the game has), a row of **your rarest achievements** that scrolls sideways (icon, name and the
share of all players who have it) and **Open on Steam**, a link to the game's store page. Your review is what you write
in the note: Steam's API has no reviews and no screenshots, and nothing here reads a page.

- **Games with no achievements** (a lot of them have none) show the card without the meter and the row, and say so.
  A game that is not in your library says that, and your private game details say how to make them public.
- **The assistant** can add the card by itself: when a capture says you finished or played a game ("finished Big Walk
  with Ana"), it calls this plugin's `game_card` tool, which matches the title against your library, as it is or
  without case, accents and punctuation. A title that is not exactly one game is **never guessed**: the card is not
  added and the assistant is told the closest few. The card appears at the end of the note, and Undo takes it out.
  Steam has no write API, so nothing is recorded in Steam or anywhere outside the note.
- **Kept up to date**: a card is drawn when it is placed and again **every four hours** from what Steam says now
  (more hours, a new achievement). Steam being slow or refusing keeps the drawing it has.
- **Calls**: the `@` menu reads your library once and keeps it (6 hours, or 5 minutes when Steam showed it as private),
  so typing asks Steam nothing in between. A card costs one `GetPlayerAchievements` call, plus one of each of
  `GetSchemaForGame` and `GetGlobalAchievementPercentagesForApp` the first time and then once a day for that game. The
  four-hour cron asks for the library once and for each game once, however many cards show it, at most 40 games a run.

## What it calls

Only `https://api.steampowered.com`, only `GET`, with your key in the request (as Steam's API asks); its
pictures (`cdn.cloudflare.steamstatic.com` and the avatar and icon hosts the API names) are loaded by your
browser or app, not by Gluos.

| Endpoint | For | When |
|---|---|---|
| `ISteamUser/ResolveVanityURL/v1` | a custom profile name to a SteamID64 | once |
| `ISteamUser/GetPlayerSummaries/v2` | your profile and what you play; your friends (up to 100 a call) | every 5 min; friends every 15 min |
| `IPlayerService/GetRecentlyPlayedGames/v1` | the last two weeks: hours | every 30 min |
| `IPlayerService/GetOwnedGames/v1` | the day you last played each game (`rtime_last_played`), and your library for the `@` menu and the cards | every 3 h; the `@` menu and a card when the kept library is old |
| `ISteamUserStats/GetPlayerAchievements/v1` | what is unlocked and when, to compare; a card's meter and rarest | the game on now every 10 min; each recent game every 2 h; each card when drawn |
| `ISteamUserStats/GetSchemaForGame/v2`, `.../GetGlobalAchievementPercentagesForApp/v2` | an achievement's icon, and the share of players who have it (needs no key) | when a game brings an unlock or a card of it is drawn, then kept a day |
| `ISteamUser/GetFriendList/v1` | your friends | every 6 h |
| `IPlayerService/GetRecentlyPlayedGames/v1`, `ISteamUserStats/GetPlayerAchievements/v1` (of a friend) | a friend's games and achievements | once an hour, at most 5 friends and 2 games each; a friend's last two weeks every 6 h |

Valve's terms allow **100,000 calls a day per key**. This plugin makes about **650** on a busy day (a game
always on, a handful of friends) and **no more than about 1,200** whatever the schedule does, about 1% of the
limit; a note's cards add a few calls each every four hours (at most 40 games, about 250 a day). Friends are read from the first 300 of your list. If Steam answers *too many requests* (429), it stops
asking for 30 minutes. Each of the three crons can be moved in Settings, Plugins, Steam, and **Refresh**
(in the Command Bar) reads everything once now.

## Not here

Reviews, screenshots, the store's pages (the card only links to one), wishlists, playtime of games older than two weeks, and a feed of what
friends did: Steam's Web API does not give them, and reading Steam's pages is not what this plugin does.
