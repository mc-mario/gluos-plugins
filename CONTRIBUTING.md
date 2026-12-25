# Contributing a plugin

1. One pull request per plugin, in `plugins/<id>/`. The folder name is the manifest's `id`.
2. Raise `version` in `plugin.json` on every change a user would get (semver: a new capability or a removed
   setting is a major change).
3. Ask only for the capabilities the plugin uses, and say in its description every outside service it calls.
4. A plugin that needs setup outside Gluos (an API key, an app) says how in its own `README.md`.
5. Use the Python standard library and `ctx`. Never import the core (`glueos`): it is not a stable interface.

Every pull request is reviewed by the maintainer before it merges: merged plugins are the only ones Gluos installs
in one click, and their code runs with the reach of the server.
