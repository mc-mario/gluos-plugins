# Floppy

Connects Gluos to your Floppy (a Yamtrack fork that keeps what you watch and play): the assistant
looks titles up, lists what you finished lately, marks one as watched or played and puts one on
your list; `@` in a note offers your Floppy titles and places their live card.

## Settings

- **Address**: where you open Floppy, such as `http://192.168.1.20:8000`. If Gluos runs in Docker,
  `localhost` is not your computer: use its address on your network or the container's name.
- **API token**: made in Floppy under **Settings › Access & Tokens**, with the watchlist and
  catalog scopes. It is kept as a secret.

When you save, the page asks Floppy for your watched films and says at the head of the Floppy
group *Connected* with how many it holds, or under the setting at fault what is wrong: nothing
answering at the address (or something that is not Floppy), or a token Floppy refuses. Floppy
busy or failing is said at the head of the group and blames no setting. Nothing is saved by the
check.
