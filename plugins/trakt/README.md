# Trakt

Lets the assistant mark a film or a series as watched in your [Trakt](https://trakt.tv) from a capture
("I watched Dune 3, a 9 for me"), put one on your watchlist, say whether you have seen it and list what
you watched lately. Typing `@` offers Trakt's titles, and a title's card in a note stays live: watched or
not, your rating, *Mark watched*, *Change rating* and *Open in Trakt*.

Gluos uses Trakt but is not endorsed or certified by Trakt.

## Connect it (once, about five minutes)

Gluos holds no Trakt keys of its own: you make an app in your own Trakt account. It is free, needs no
approval while only you use it, and has no secret to keep.

1. You need a Trakt account and a verified GitHub account. In Trakt, open
   [Settings, Apps](https://app.trakt.tv/settings/apps/api) and connect GitHub once in its developer
   panel.
2. [Make a new app](https://app.trakt.tv/settings/apps/api/new). Give it any name. As the redirect
   address put the address you open Gluos at followed by `/api/v1/plugins/trakt/oauth/callback`, such as
   `https://gluos.example.com/api/v1/plugins/trakt/oauth/callback`. It must be exactly that, capitals
   too. Leave it as a **Development** app: you can sign in to it, and nobody else needs to.
3. Copy the app's **Client ID**. If Trakt also shows a client secret, leave it there.
4. In Gluos, Settings, Plugins, Trakt: paste the client ID and turn the plugin on.
5. Press **Connect to Trakt** on that page and sign in. You come back to the page, which then says
   *Connected*.

**Trakt deletes an app nobody has used for 30 days**, and one only tried out in its first 30. Using
the plugin is using the app, and so is keeping a card in a note, which is read again every six hours. If
Trakt did delete it, the plugin's page says the client ID was refused: make another app, paste its client
ID and connect again. Your history in Trakt is not touched.

If Trakt ends the sign-in, the page says so: press **Connect again**.

## What the page says

Right after **Save**, the page asks Trakt once. Signed in, it says *Connected as* your Trakt username.
Before you connect it says *Connect your Trakt account*, once Trakt has taken the client ID; a client ID
Trakt refuses (an app it deleted, say) is shown under the setting, with where to make another. If Trakt
does not answer, it says so and blames no setting.

## What to know

- Trakt has films and series, no games.
- A rating is a whole number from 1 to 10. An 8.5 is not rounded: the film is marked as watched and the
  note says the rating was left out. Trakt keeps one rating per title.
- Marking a series as watched marks its aired episodes you had not watched yet, and only those.
- **Undo** on the note takes out what was added, and puts back the rating and the place on your
  watchlist the title had before.
- A card's poster is kept in Gluos while the card is in a note, as Trakt asks, and deleted after. The
  first 20 titles have one.
- A title the assistant marks as watched or plans from a note also heads that note's details, with the
  same card, unless another plugin's card got there first. It goes once the note no longer holds the
  title's card, at the latest six hours later.
- Marking, rating and planning are outside actions, so they follow the **Trakt record** level in
  Autonomy: turning the plugin on lets it act on its own; set it to ask first and it does nothing without
  you.
- With Floppy on too, the assistant writes in each: they are two separate records.
