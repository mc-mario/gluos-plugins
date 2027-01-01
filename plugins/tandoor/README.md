# Tandoor

Connects Gluos to your own [Tandoor Recipes](https://tandoor.dev): the assistant finds your recipes,
creates one from a note, corrects it, gives it a photo and puts recipes on the week's menu. The Home
block *Menú de la semana* shows that menu each morning (07:00) and after every change, and leaves Home
while nothing is planned that week; it ends with its week. Its words are in Spanish, as its owner wrote
them.

## Set it up

1. **Address.** Where you open Tandoor, such as `https://recipes.example.com` or
   `http://tandoor:8080`. If Gluos runs in Docker, `localhost` is the container, not your computer: use
   the Tandoor container's name on a shared network, or `http://host.docker.internal:<port>`.
2. **Token.** In Tandoor, open your profile (*Settings*, *API*) and create an API token with the
   `read write` scope. Paste it as it is; `Token abc…` or `Bearer abc…` work too. A session token
   (`X-Session-Token`) or an OAuth2 token also work: the plugin tries `Token`, `Bearer` and the session
   header in that order and keeps the one Tandoor accepts.
3. In Gluos, Settings, Plugins, Tandoor: fill both and turn it on.
4. Writing to Tandoor (create, update, photo, menu) is the action class `tandoor_recipe`: until you
   allow it there, those tools change nothing and say so. Reading never needs it.

When you save, the page asks Tandoor for one recipe and says at the head of the Tandoor group
*Conectado* with how many recipes it holds, or under the setting at fault what is wrong: nothing
answering at the address (or something that is not Tandoor), an address that sends elsewhere, or a
token Tandoor refuses with each of the three headers. Tandoor failing, or something in front of it
blocking the request, is said at the head of the group and blames no setting. Nothing is saved by
the check.

The token is kept in Gluos's database and never shown in an answer, a log or an error. The plugin never
follows a redirect, so the token cannot be sent to another address. Requests carry a browser
User-Agent: a Tandoor behind Cloudflare otherwise refuses them with *Error 1010*.

## What to know

- **Steps and ingredients.** Tandoor keeps the ingredients inside the steps, so a new recipe's
  ingredients go in its first step, and every step is sent with its (possibly empty) list of
  ingredients, which Tandoor requires. Correcting only the steps keeps the ingredients, and the other way
  round.
- **Photos.** Tandoor opens the picture itself and keeps only JPEG, PNG, WebP or GIF of at most 15
  megapixels, whatever the file is called. The plugin looks first: a HEIC or AVIF picture, a web page
  instead of a picture, or one that is too large is refused without sending it, in plain words. An
  iPhone JPEG that carries a second picture (an MPF segment, which Tandoor reads as MPO and refuses) is
  sent without it.
- **Menu.** Meal types are Tandoor's own (`status` lists them). A recipe or a meal type that does not
  match exactly one is never guessed: the answer lists the close ones. The paths and the body shape of
  Tandoor's meal-plan API changed between versions; the one that works is remembered.
