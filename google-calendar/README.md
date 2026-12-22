# Google Calendar

Lets the assistant add an event to your Google Calendar from a capture ("Cena con Ana el viernes a las
21:00"), list what is coming up and find an event by words. The note then shows one line, such as
*Event added to Google Calendar, Friday 12 December, 21:00*.

Turned on, it also puts your calendar's events on the days of Notes' calendar, past days too: pressing
a day lists them first, and **Note** on one makes a note linked to it. Notes reads them when it shows a
day or a month, and keeps what Google answered for a minute.

Times are read in the timezone GlueOS runs in (`GLUEOS_TIMEZONE`). Nothing leaves GlueOS except the
calls to Google, and the plugin only adds and reads events: it never deletes or changes one. The
scope below, `calendar.events`, already allows reading them.

## Connect it (once, about five minutes)

GlueOS holds no Google keys of its own: you make them in your own Google Cloud project.

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project (or pick one) and
   turn on the **Google Calendar API** (APIs & Services, Library).
2. APIs & Services, OAuth consent screen: choose *External*, fill in the name and your email, and add
   yourself as a **test user**. Then, under Audience, press **Publish app**: a project left in
   *Testing* makes Google end the access after seven days. You do not need Google's review
   for an app only you use; the "unverified app" warning is yours to accept.
3. Credentials, Create credentials, **OAuth client ID**, type *Web application*. As the authorized
   redirect URI add the address you open GlueOS at followed by
   `/api/v1/plugins/google-calendar/oauth/callback`, such as
   `https://glueos.example.com/api/v1/plugins/google-calendar/oauth/callback`. Google takes only an
   `https` address with a real domain, or `http://localhost`. Keep the **client ID** and **client
   secret**.
4. In GlueOS, Settings, Plugins, Google Calendar: paste the client ID and the client secret, leave the
   calendar as `primary` (or give another calendar's ID, found in that calendar's settings under
   *Integrate calendar*) and turn the plugin on.
5. Press **Connect** on that page and sign in with your Google account. You come back to the page, which
   then says *Connected*.

If Google ends the access (you revoked it, or changed your password with certain account types), the
plugin's page says so: press **Connect again**.

Set up before version 0.2.0? A refresh token you pasted keeps working, and is no longer used once you
press Connect (add the redirect URI of step 3 first).

Adding an event is an outside action, so it follows the **Google Calendar write** level in Autonomy:
turning the plugin on lets it add events on its own; set it to ask first if you would rather approve
each one.
