# Unsplash banner

Each morning (07:35) shows a random landscape photo from [Unsplash](https://unsplash.com) as a banner on
Home, without date or credit: only the photo. It keeps the latest ones (14 by default, up to 50) with
their page on unsplash.com; ask the assistant for any of them (tool `recent_photos`). Its words are in
Spanish, as its owner wrote them.

## Set it up

Nothing to set up: no account and no key. Turn it on in Settings, Plugins. Optional settings:

- **Topic** (`query`), such as `mountains`; empty is any landscape.
- **How many to keep** (`keep_limit`), 1 to 50.

## What to know

- It asks the address Unsplash's own website uses for a random photo
  (`unsplash.com/napi/photos/random`), which needs no key but is not Unsplash's published API: Unsplash
  may change or close it. When it does not answer, or brings nothing usable, the photo of the day comes
  from [picsum.photos](https://picsum.photos) instead, and the history says so.
- The photo is copied to Gluos (at most 5 MB), so the banner does not depend on Unsplash once shown. A
  second morning run the same day downloads nothing; *refresh* brings another photo and replaces the
  day's.
- If neither answers, the banner keeps the photo it had and the plugin shows as failing until the next
  run.
