# PPL.6 · Steam

How the shots of the visual check were taken, on the plugin `steam` of this checkout and invented data. The PNGs are
not committed except three; with a checkout of the core:

```sh
docs/shots/steam/run.sh <core checkout> <out dir> [playing offline private key]
```

`run.sh` copies the plugin to a temporary folder with its one address (`API`) pointed at `stub.py`, a stand-in for
`api.steampowered.com` with invented data, runs a throwaway Gluos on it (`GLUEOS_PLUGIN_FENCE=none`, so the handler runs
in the server's process and reaches the stub on this machine), `seed.sh` turns the plugin on with a fake key and puts the
three blocks on Home, and `steps-home.json` takes each state. The plugin on disk is never changed and no real Steam call
is made. Game pictures are real games' square icons on Steam's image servers (the shape and size the API's `img_icon_url`
gives). Real avatars and achievement icons are square as well but need a real key and are real people's, so the stub
stands in other games' icons for them, one distinct picture each: an avatar or an achievement's picture does not belong to
the person or the game next to it.

| Scenario | What it shows |
|---|---|
| `playing` | *Playing Path of Exile 2 since 15:11*, five recent games, your achievements (tab You) and a friend playing and two friends' unlocks (tab Friends) |
| `offline` | *Last seen today 12:13* and the block's status *3 h ago* |
| `private` | a profile that is not public: each block says so, and the friends list says its own |
| `key` | a key Steam refuses: each block says so |

Each at 1440 and 390 wide, light and dark; `home` is the tab You, `friends` the tab Friends.

Committed: `playing-home-1440-light.png` (the three blocks on the desktop), `playing-friends-390-dark.png` (the tab
Friends on a phone, dark) and `private-home-390-light.png` (a profile that is not public).
