# GitHub releases

Follow the releases of the GitHub repositories you care about, and let a note you write about one offer to follow it.
No model runs anywhere in this plugin.

## What it does

- **A block on Home, *Releases*** (the list column): one row per repository you follow, newest release first. A row
  reads `owner/name · version`, the first line of the release notes in plain words (no Markdown, no heading, no date
  the release repeats) and how long ago it came out, and opens the release on GitHub. A repository GitHub could not
  answer for is marked on its own row (with what was read last time, when there is something); one with no release
  yet says *No releases yet*.
- **A question in Now** when a note you write or capture links a repository you do not follow: *Follow releases of
  owner/name?*, the latest version and its age under it, **Follow releases** or **No**. It is asked once per
  repository, whatever came of it: answered either way, dismissed or left to expire after seven days. **No** is
  remembered, so that repository is never asked about again. A repository with no release yet, or that GitHub did not
  answer for, is not asked about (there is nothing to follow, or nothing known); the note's next save looks again.
- **Follow** adds the repository to the *Repositories* setting and puts a card at the top of that note: the
  repository, *Following*, its latest version with how long ago, and **Stop**. Your own words in the
  note are never touched. If another plugin already heads the note, the repository is followed and the note is left
  alone.
- **Stop** (on the card, or by removing the repository from Settings) stops following. The card goes with it: at once
  from the button, at the next hourly run when the setting was edited.

## Settings

| Setting | |
| --- | --- |
| Repositories | Up to 30, each as `owner/name` (a github.com address pasted whole is read too). Follow in Now adds one here. |
| Read-only token | Optional. See below. |
| GitHub address of the API | `https://api.github.com`. Change it only for a GitHub Enterprise Server (its API address); the repositories it asks about in notes are still `github.com` addresses. |

## What the page says

Right after **Save**, the page checks the token, when one is set: *Connected as* your GitHub login, or the token
refused, under the setting, with where to make a new one. With no token it says it reads public repositories, 60
reads an hour, and asks GitHub nothing. It does not ask about each repository (that would cost a read each): one
GitHub does not know says so on its own row of the block.

## How often, and GitHub's limit

Every hour (at minute 7) each followed repository's latest release is read from `api.github.com`, and the **Refresh** command does it at once. Each read sends the `ETag` of the one before in `If-None-Match`: when
nothing changed GitHub answers `304`, which costs none of the reads it allows.

GitHub allows **60 reads an hour without a token**. The plugin counts the reads that were not a `304` in the current
clock hour and never goes past 55 of them without a token (the last few are for the questions about notes); a
repository left out because the hour is used up says so on its row, and the ones read longest ago are read first, so
nothing starves. With 30 repositories and no token an hour is never in danger: a `304` is free, and a new release
costs one read.

A token is only needed for a higher limit (5,000 an hour) or to follow a private repository. Create one at
github.com/settings/tokens: for public repositories a token with **no permissions at all** is enough; for a private one
give a fine-grained token read access to *Contents* of that repository. It is kept as a secret, sent only to the
GitHub address above as `Authorization: Bearer`, and never shown again.

## What it reads and keeps

Only `api.github.com` (`GET /repos/<owner>/<name>/releases/latest`), and your notes' text to find `github.com/owner/name`
addresses (`objects:read`: the text is read in memory and never stored). It keeps, as its own records, each repository's
last release and `ETag`, the questions it asked and your answers, which notes it heads and the reads of the hour. It
writes nothing to your notes.

## Tests and the visual check

`tests/test_github_releases.py` fakes only GitHub (`urllib.request.urlopen`). To see it on a throwaway server without
the network, point the *GitHub address of the API* setting at a stub that answers `/repos/<owner>/<name>/releases/latest`
(the seed in `docs/shots/ppl-4/seed.sh` here does).
