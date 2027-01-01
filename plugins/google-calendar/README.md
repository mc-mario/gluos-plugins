# Google Calendar

Lets the assistant add an event to your Google Calendar from a capture ("Cena con Ana el viernes a las
21:00"), list what is coming up and find an event by words. The note then shows one line, such as
*Event added to Google Calendar, Friday 12 December, 21:00*.

Turned on, it also puts the events of the calendars you choose on the days of Notes' calendar, past
days too: pressing a day lists them first, and **Note** on one makes a note linked to it. Notes reads
them when it shows a day or a month, and keeps what Google answered for a minute.

Times are read in the timezone Gluos runs in (`GLUEOS_TIMEZONE`). Nothing leaves Gluos except the
calls to Google, and the plugin only adds and reads events: it never deletes or changes one. It asks
Google for two scopes: `calendar.events`, to add and read events, and `calendar.calendarlist.readonly`,
to offer your calendars by name.

## Connect it (once, about five minutes)

Gluos holds no Google keys of its own: you make them in your own Google Cloud project.

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project (or pick one) and
   turn on the **Google Calendar API** (APIs & Services, Library).
2. APIs & Services, OAuth consent screen: choose *External*, fill in the name and your email, and add
   yourself as a **test user**. Then, under Audience, press **Publish app**: a project left in
   *Testing* makes Google end the access after seven days. You do not need Google's review
   for an app only you use; the "unverified app" warning is yours to accept.
3. Credentials, Create credentials, **OAuth client ID**, type *Web application*. As the authorized
   redirect URI add the address you open Gluos at followed by
   `/api/v1/plugins/google-calendar/oauth/callback`, such as
   `https://glueos.example.com/api/v1/plugins/google-calendar/oauth/callback`. Google takes only an
   `https` address with a real domain, or `http://localhost`. Keep the **client ID** and **client
   secret**.
4. In Gluos, Settings, Plugins, Google Calendar: paste the client ID and the client secret and turn the
   plugin on. The page shows the redirect address to register in step 3.
5. Press **Connect** on that page and sign in with your Google account. You come back to the page, which
   then says *Connected as* your account.
6. Under **Calendars**, tick the ones whose events should show in your day. None ticked is your main
   calendar. A new event goes to the first one ticked.

If Google ends the access (you revoked it, or changed your password with certain account types), the
plugin's page says so: press **Connect again**.

Set up before version 0.2.0? A refresh token you pasted keeps working (it is under the page's advanced
settings), and is no longer used once you press Connect (add the redirect URI of step 3 first).

Set up before version 0.3.0? The calendar you had chosen is now the one ticked under Calendars. Press
**Connect** again once, so Google lets the plugin read the list of your calendars: until then events
still show, and the page says to connect again.

Adding an event is an outside action, so it follows the **Google Calendar write** level in Autonomy:
turning the plugin on lets it add events on its own; set it to ask first if you would rather approve
each one.
