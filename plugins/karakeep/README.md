# Karakeep

Keeps links in your [Karakeep](https://karakeep.app) (the self-hosted bookmark and read-later app),
finds and reads bookmarks there for the assistant, and every Sunday suggests a few unread ones that
fit what you have been writing about.

## Settings

- **Address**: where you open Karakeep, such as `http://192.168.1.20:3000`. If Gluos runs in Docker,
  `localhost` is not your computer: use its address on your network or the container's name.
- **API key**: made in Karakeep under **Settings › API Keys**. It is kept as a secret.

When you save, the page asks Karakeep who the key belongs to and says at the head of the Karakeep
group *Connected as* your name, or under the setting at fault what is wrong: nothing answering at
the address (or something that is not Karakeep), or a key Karakeep refuses. Karakeep busy or
failing is said at the head of the group and blames no setting. Nothing is saved by the check.
