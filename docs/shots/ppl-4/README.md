# PPL.4 · GitHub releases

The PNGs of the visual check are not committed. To take them again, with a checkout of the core at `core.lock`:

```sh
docs/shots/ppl-4/run.sh <core> <out dir> [asked|following]   # both states by default, about 10 minutes
```

It runs on the throwaway server of the core's `scripts/web-check.sh` (with its queue worker, since the question is made
by an event) and a stand-in for api.github.com, `stub.py`: four repositories with a release dated relative to the
moment of the request, one that fails with a 502, ETags that answer `304`. `seed.sh` turns the plugin on with the stub
as its *GitHub address of the API* setting, follows four repositories and captures a note that links a fifth.

| Shot | What it is |
|---|---|
| `asked-home-home` | Home: the *Releases* block (one repository failing) and the question in Now |
| `asked-home-question` | the question open, with *Follow releases* and *No* |
| `following-home-home` | Home after *Follow releases*: the fifth repository joined the block |
| `following-note-note` | the note after it: the card at its head (on a phone, in *About this note*) with Stop |

Each at 1440 and 390 wide, light and dark. The look is the core's `docs/mockups/personal-plugins.html`, states
`#escritorio` and `#github`.
