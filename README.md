# Usher

A Telegram bot and web admin panel that sit in front of a Plex server and its [Seerr](https://seerr.dev/) request manager. Users sign in with Plex, which gives each one a Link. They then request movies and shows, browse what is trending, get told when a title becomes available, and report problems as Tickets. Requests and Tickets are made in Seerr as the actual user. The bot can also fix a bad file by telling Radarr or Sonarr to delete it and search again, and the Admin can invite people to the Plex server. First-run setup is done through the built-in web admin panel.

## Features

- **Link**: `/account` opens the Account Hub, where a User links or unlinks their Plex sign-in. It is a Plex OAuth flow, so no usernames or passwords are typed into Telegram. The User's Plex token is encrypted at rest and used to authenticate to Seerr on their behalf.
- **Requests**: a Linked user asks for a movie or show with `/request`, and the Request is made in Seerr as that user. A Request that needs approval gets a Progress card that says 'Waiting for approval' until it is approved or declined, then edits itself in place as the title is grabbed, downloaded and becomes available. `/requests` lists a User's own Requests and cancels pending ones. The Admin sees everyone's.
- **Discover**: `/discover` opens the Discover Hub: Search, Trending, Coming this week and My subscriptions, which is left out when the server can send no Subscription message. `/discover <title>` searches at once, with the same search and results as New request. Search ends back at Discover. `/trending` browses what is trending, with `movies`, `tv` and `upcoming` as optional arguments, and the Hub's Trending opens the same list. In every Trending list and in Coming this week a number opens the title's page and Request is on that page. The Genres button picks Movies or Shows, then a genre, and lists that genre's titles. A title's page has a More like this button that lists similar titles the same way, and for a User with a Link a Plex watchlist button that adds the title to their own Plex watchlist.
- **Title page**: a number in `/request` or Discover search results and in every Trending list and in Coming this week, and the details buttons in a Digest or Coming soon open a title's page, as a new message under the list: its poster, its details and the button that fits the title. A title nobody has asked for offers Request, which opens the season picker for a show. For a movie, Request on a page opened from `/request` search results sends the Request at once, with no confirm step: that page shows how many requests the User has left, when they have a limit, and Request in 4K beside Request for a User allowed 4K. A Request button from an older search sends nothing and says so: that the menu is from an older search while a /request is open, or that it is out of date once no /request is open. During the Admin's Request for someone, the page names the person, offers only its Request buttons and Dismiss, and files the Request as that person. If the pick was lost meanwhile, nothing is filed, and a Trending number, another page's Request or Request remaining seasons tapped while it is open is refused until it is finished or cancelled. Request on a page opened anywhere else opens the confirm step for a movie. A title on its way offers Subscribe, and a movie on its way also Request in 4K to a User allowed 4K while the 4K copy is not requested or available. The exception is a movie the User Requested themselves, other than in 4K only, while the Admin has Request updates to requesters on: its page says they will get a DM when it is available, and offers no Subscribe. A show that is here offers Subscribe. A show that is here or on its way also offers Request remaining seasons when a season is left to request, and Pick seasons follows it, each on its own row, when two or more are left: it opens the season picker with only the seasons not yet here or requested. A User whose season limit is smaller than the seasons left is offered Pick seasons and not Request remaining seasons, which could only fail. A movie that is here offers Watch now when Seerr has its link, and Request in 4K to a User allowed 4K while the 4K copy is not requested or available. A blocklisted title offers neither Request nor Subscribe. Unsubscribe shows whenever the User is subscribed. More like this, Dismiss and, for a User with a Link, Plex watchlist stay under these buttons. A User without a Link who taps Request, Request remaining seasons or Subscribe is told to link first.
- **Subscriptions**: the Subscribe button on a title's page asks to be told about it. For a movie that is one ping when it arrives. For a show it is a ping when it arrives, if it is not on the server yet, and one for each new episode after. The Requester's availability DM and the notices to subscribers carry a ▶️ Watch now button that opens the title in Plex once Seerr has its link. `/subscriptions` lists and removes a User's own, and `/follows` typed does the same. It is the same list as Account, Notifications, Subscriptions.
- **Tickets**: `/tickets` opens the Tickets Hub, with buttons to report a problem and to list open Tickets: a User sees their own, the Admin sees everyone's. A Ticket records the title, an Issue type (Video, Audio, Subtitles or Other) and, for TV, its Scope: one episode or one whole season. Replies post back to Seerr as comments, and Tickets can be closed from Telegram: the Admin from any Ticket, a User from a Ticket they filed, whose card and reminder and comment messages have a Close button with a confirm.
- **Fixes**: the Admin can start a Fix from a Ticket. **Redownload** deletes the file and searches again. **Mark failed** blocklists the current release when one is found, deletes the file, then searches again. Progress shows on a Progress card in the chat where the Fix was started. The result, or a timeout, comes by DM, and in that chat only when the DM can't be sent. When an Admin's Redownload or Mark failed on someone else's Ticket lands, Usher also comments on that Ticket as the Admin, naming what was replaced and asking the Reporter whether it is working now. For a whole season or show it gives the number of episodes. The comment is skipped on the Admin's own Ticket, on a timeout or a failure, and when the Ticket is already resolved. A Seerr error on the comment is logged and does not hold back the Admin's own DM. On someone else's Ticket the completion DM, the note prompt and the confirmations talk to the Admin as the person doing the fix: the completion DM offers Close it or Add a note for the Reporter, the note prompt asks what the Reporter should see, and the confirmations read Note added and Ticket closed. When whose Ticket it is can't be read, the completion DM and the note prompt call the Reporter "the Reporter". On the Admin's own Ticket the wording is unchanged.
- **Auto-fix**: for Video / Audio / Subtitles Tickets, the Reporter can start a Redownload themselves on one episode or movie, gated by the Admin's allowlist and daily limit (see [Auto-fix details](#auto-fix-details)). On an Audio Ticket it is a Mark failed, so the current release is skipped if it can be identified. If the replacement is the same release that was removed, or an Audio Ticket's new file still lacks the title's original language, or a Subtitles Ticket's new file has none of the Reporter's Subtitle languages, the Progress card says so as a hint, naming what is lacking, and the day's use is given back to the Reporter, who can tap Ask the Admin to try a different release. That sends the Admin one DM, once per Ticket. An optional switch makes Usher run Mark failed by itself on a Reporter's repeat. When a Fix already ran on the same title in the last 30 days, the offer warns first.
- **Subtitle fix**: with Bazarr connected, a Reporter's Subtitles Ticket on one episode or a movie offers No subtitles, Wrong subtitles, Out of sync and Report to Admin instead of the delete-and-search offer. All three leave the video alone and take the Reporter's language the same way: the Reporter's only Subtitle language, or one picked from a list when they have several or none. The list shows their own languages first, then those already on the file, then Bazarr's enabled ones. No subtitles asks Bazarr for that language. Wrong subtitles needs a separate subtitle file in the language. It blacklists the file when Bazarr's history for the title shows which download it was, otherwise deletes it, and the Reporter reads that the old subtitle was removed and a search for a new one started, either way. It is done when a separate subtitle in the language has a new path, size or Bazarr row id, and a timeout gives the use back. Out of sync needs a separate subtitle file too. It asks Bazarr to sync that file, letting Bazarr pick the reference, and watches the title's history for a new finished sync of that language for up to 15 minutes. A timeout says the sync could not be confirmed and keeps the use. With no separate subtitle in the language the Reporter is offered No subtitles or Report to Admin. With only a built-in one, they are offered Report to Admin only. Nothing is changed in either case. A fix is logged in `autofix_events` as a "subtitle search", "subtitle replace" or "subtitle sync". The three follow the same allowlist, daily limit and per-title lock as Auto-fix, and the Admin has no Auto-fix. They also get a recent-Fix warning like Auto-fix's that counts only subtitle Fixes. Every minute for up to 30 minutes, or 15 for a sync, Usher checks the title. A search shows its result when it finds a subtitle in the language that was not there before, a replace when it finds a new one, and a sync when it logs a new finished sync. Then the Progress card is edited, a comment is added to the Seerr Ticket and the Reporter gets the usual "Did this resolve the problem?" with Ask the Admin, which the Admin does not get. When the Admin's Fix is on someone else's Ticket, or when whose Ticket it is can't be told, the Admin is asked to close it or add a note for the Reporter instead. When nothing appears the Reporter is told and the day's use is given back, except for a sync, which may have run. If the file changed meanwhile, Usher stops waiting and says so with a neutral message. The use is given back for a search or replace, and kept for a sync, which may have run. A language the file already has is not searched. The Reporter is offered Wrong subtitles, Out of sync and Report to Admin instead, or only Report to Admin when the file has it built in, and no use is spent. A second fix for the same title and language is refused while one is pending. A restart does not lose a running check. Whole-season Subtitles Tickets, and every Subtitles Ticket without Bazarr, behave as before. The Admin's Fix menu on a Subtitles Ticket for one episode or a movie, with Bazarr and the matching Radarr or Sonarr connected, adds Search subtitles, Replace subtitles and Sync subtitles beside Redownload and Mark failed. Each runs the same fix as the Reporter's matching choice. The language comes from the Ticket's Reporter: for Search and Sync, their only Subtitle language when the list would offer it, else a picker. Replace always shows the picker, so the Admin sees the language before a subtitle is blacklisted or deleted. There is no daily limit. The per-title lock and the poller are the same, and the Seerr comment says the Admin requested the fix. The video is left alone: only Redownload and Mark failed delete the current video file.
- **Subtitle languages on titles**: with Bazarr connected, a Request or Subscribe adds the User's Subtitle languages, and the Admin's Always get languages, to the title's Bazarr language profile. A User who has not tapped a language or None on their Subtitles card has the Admin's Default for users, and can pick None. Usher reuses a Bazarr profile with the title's current languages plus the new ones and the same original-format and must-contain filters, or creates one named like "Usher: English + Spanish". The new profile drops the title's cutoff, and puts a language held in an either-or group in a group of its own, so Bazarr looks for every added language. It only adds: a language already on a title stays, and Bazarr's other profiles are sent back with their content kept, an enhanced one in its grouped form. Usher keeps each title's languages, and every 6 hours a pass tries up to 100 saved titles, least recently tried first, and adds any language a title's profile lacks, so a title Bazarr does not list yet gets them once Bazarr lists it, however long that takes, and a movie whose file was replaced gets them back. A language you removed by hand in Bazarr comes back when its title's turn comes in a pass. Usher keeps up to 1000 saved languages and, past that, drops titles whose languages are already added first, then the oldest. Every 6 hours a pass also works through the titles with no profile, up to 200 of each kind, and gives them the Always get languages. It does nothing when Always get is empty. Changing a User's languages later does not change titles they already Requested or Subscribed to. The Bazarr page sets Always get and Default for users, and with Bazarr not connected or not answering it says so and the rest of the page still saves.
- **Subtitle fetch**: with Bazarr connected and "Fetch subtitles for tracked titles" on, Usher asks Bazarr every 6 hours for the subtitle languages Users chose, on every movie and show they Request or Subscribe to. The first pass runs about 3 minutes after the job is scheduled: at start, or when a settings save first leaves Bazarr connected. It starts a search only for a language that is not already on the file, separate or built in, and not covered by the title's Bazarr language profile. A profile entry that is forced-only or tied to an audio condition does not count, nor does one the profile's cutoff or an either-or group lets Bazarr stop before. It runs at most "Searches per pass" at a time, and retries a missing language after 1, 3 and 7 days before giving up on that file. A search Bazarr refuses with a 4xx other than 401, 403, 408 or 429 counts as one of those tries. A title with no profile is skipped, unless Always get gives it one, as Subtitle languages on titles describes. The Subtitle languages section of the Bazarr page switches languages on or off.
- **File languages on Tickets**: the Admin's Ticket card and new-Ticket DM for one episode or a movie carry one line such as "Audio: eng, jpn. Subtitles: eng (separate), spa (built in)". The audio and built-in subtitle languages come from the media info Radarr or Sonarr keep for the file. With Bazarr connected, the separate subtitles come from Bazarr. The line is left out when Radarr or Sonarr cannot say or is slow, or the Ticket covers a season. That lookup shares the 8 second limit of the Tautulli lines. A Bazarr that is slow or failing only leaves out the separate subtitles. A Reporter never sees it. A Subtitles Ticket's missing language counts as a Repeat, with the refund and Ask the Admin, but never triggers blocklist-on-repeat.
- **Tautulli**: with Tautulli linked in the panel, Usher adds Now playing on the Admin's Status (who is watching, with a Stop button per stream, with or without a message to the viewer), the Reporter's playback details on the Admin's Ticket DM and Ticket card (player, platform, direct play or transcode, codecs, date, never shown to the Reporter), a transcode tip at the start of the Auto-fix offer and the Subtitle fix choice, Popular here this week in `/trending`, `/mystats` and a My stats button in the Trending list, the Inactive Shares list, and Tautulli's recently added list as the source for new-episode pings and the Digest. Popular here this week lists the server's most watched titles over 7 days, each opened as a full title page with its poster and status, and leaves out a title the request service can't find. My stats shows your plays and watch time for 7 and 30 days, and your most watched titles. The transcode tip shows when the Reporter's last play of that title was transcoded. It names which of video, audio and subtitles were converted, and a step to try first: set the app's video quality to Original or Maximum. It is left out for a direct play or direct stream, no play found, or a lookup error or timeout. `/mystats`, automatic Subscriptions, the transcode tip and the playback lines match a Linked User's watch history by the Plex account id saved at `/link`. A Link made before the id was saved has it read from its sign-in token. When plex.tv cannot be reached or is failing for the moment, meaning a connection error, no answer within 3 seconds, or an HTTP 408, 429, 500, 502, 503 or 504 reply, the Plex username is used only if exactly one active Tautulli user has it and that user's id is not saved on another Link. A token that plex.tv refuses, or that is missing or cannot be decrypted, gives no name match, so nothing of that history is used. In the playback lines, a Reporter with no Link is still matched by username or email.
- **Shares**: the Admin can `/invite` someone to the Plex server by email or Plex username, choosing the Libraries to share, and `/uninvite` them. The Admin Hub also has a Share list, where each Share can be viewed and removed, or given an expiry date of 7, 30 or 90 days, which can also be chosen while sending an Invite. The Shares list marks a Share that has an expiry date with ⏳. Three days before the date the Admin is reminded, with Extend 30 days, Let it end and Remove now, and Remove now asks to confirm like the Share view does. A Linked holder is told to ask the Admin. On the date the bot removes the Share itself, retrying hourly if Plex refuses. With Tautulli linked, its Inactive button lists the Shares that haven't watched anything for a set number of days, or never. The default is 60 days, set on the panel's Tautulli page. Each opens the usual Share view with Remove. An Invite is a Share the recipient has not accepted yet, and `/uninvite` removes either kind.
- **Access asks**: when someone's Plex sign-in is rejected by Seerr during Link, the failure message offers Ask for access, except to the Admin and while their Invite is listed as pending. They see what the Admin will get: their Telegram name, their @username if they have one, their Plex username and their email. Then they tap Send. The Admin gets a DM with Approve and Ignore, with Tell them to accept in place of Approve when an Invite is already pending. The DM also says, when Usher can read the Share list, whether they already have a Share. Approve opens the Invite flow at the Library picker with the email filled in (cancelling it leaves the ask open); once the Invite is sent, the person gets a message to accept it in Plex and link again. If a Share is already listed when the Admin taps that button, or Plex refuses the Invite as already shared, the ask closes and the person is messaged instead. Ignore marks the ask ignored and tells the person nothing. Limits: one open ask per person, no new ask for 7 days after an Ignore, at most 10 open asks, and asks older than 30 days are deleted.
- **Broadcast**: the Admin Hub's 📣 Broadcast asks for a message, shows a preview with Send and Cancel, then sends it as plain text (so `*` or `<` arrive as typed) under a "📣 From the Admin" header to every Linked user except the Admin, at up to 25 messages a second. The preview becomes a report of how many got it and how many couldn't be reached (a user who blocked the bot counts as not reached). Each recipient is recorded as it is sent, so a restart carries on without repeats. The message is limited to 3500 characters.
- **SABnzbd priority**: with SABnzbd connected, the Admin can have downloads that Requests and auto-fixes trigger bumped up its queue, at High priority or Force. The bump applies once per download. The Admin Hub also gets a ⏯ Downloads button there: it shows whether SABnzbd is paused, its speed, limit and what's left, with Pause, Pause 30 minutes, Resume and speed limit buttons (25%, 50%, 75%, No limit). A percent limit needs a maximum speed set in SABnzbd; the bot says so when it is missing.
- **Service alarms**: the Admin gets a DM when Radarr or Sonarr reports a new warning or error, or a disk has less free space than the limits set on the panel's Alarms page, checked every 5 minutes. The default limit is under 10%. A GB limit can be added, and then whichever is hit first counts. A limit of 0 leaves it off. Each problem sends one DM, and one more when it clears. Switch health and disk alarms on or off on the same page. The Admin also gets a DM when the Plex server goes offline after two failed checks in a row, using plex.tv and, if linked, Tautulli. Another DM says when it is back, and this alarm has its own switch. /status lists Radarr and Sonarr health, free space per disk and whether Plex is online.
- **Coming this week**: the Discover Hub's Coming this week button lists episodes airing and movies releasing in the next 7 days from Sonarr and Radarr, with an Only my subscriptions filter, offered to anyone who may Subscribe, the Admin included, that keeps only the shows you are subscribed to and leaves movies out. Each entry is numbered and its number opens the title's page, as a new message under the list. An entry with no movie-database id has no number button.
- **Request remaining seasons**: a show's title page offers Request remaining seasons, and its "available" notice offers it to Linked users, when a season can still be requested. A confirm lists the seasons, and Send requests them all in one tap. Seerr skips seasons already available or requested, and your quota applies as for any Request. With two or more seasons left, Pick seasons follows it, each on its own row, and opens the season picker with only those seasons, then the same confirm and 4K choice as a new show. A User whose season limit is smaller than the seasons left sees only Pick seasons.
- **Subscriptions**: users see one word, Subscribe. Subscribe on a movie's title page tells you once when it arrives. Subscribe on a show's title page or "available" notice tells you when it arrives and pings you for each new episode after, with Watch now. You get one message for a show's arrival: if "Now available" reached you first, the episodes recorded up to an hour after it, and any before it, are left out of the episode message, and if an episode message came first, "Now available" does not follow. Later episodes still get their own. Unsubscribe on the same card, a ping or the Subscriptions list under Account, Notifications removes it, and a show you followed in an earlier version shows there as Subscribed. Episodes that land together come as one message. A poller checks Radarr and Sonarr imports every 15 minutes, or Tautulli's recently added list when Tautulli is linked. Manual additions count too, season packs are expanded to their episodes, and items Plex has not matched yet are retried for 6 hours. With Tautulli linked, a daily job also subscribes you to shows you have watched 2 or more episodes of in the last 30 days. It sends one message with an Unsubscribe button, or, when several shows are found in one pass, one summary with a numbered Unsubscribe button for each. Either message goes out only while the Admin's new-episode pings switch is on. The job can be switched off with the Automatic subscriptions switch on the Subscriptions page under Account, Notifications, which shows only when Tautulli is linked and you are Linked. **Digest**: under Account, Notifications, Digest each User ticks Daily, Weekly and/or Monthly, each shown with its schedule in plain words, such as "Weekly: Sundays at 6:00 PM CST". Everyone starts on Weekly. Each Digest lists what was added to the server since the last one of its frequency, and a first one covers 1 day, 7 days or one month. A period with nothing new sends nothing, and only Linked users get it. The Admin sets the Digest and Coming soon switches, three schedule slots with a switch each, Daily at an hour, Weekly on a day at an hour and Monthly on the 1st, the 15th or the last day at an hour, and the time zone on the panel's Messages to Users page, or on the Admin Hub's Settings, Messages to Users, Time zone card, where the Admin types a city or zone name, such as Chicago or Europe/London, and the bot saves it when one zone matches or offers the matches as buttons. The Admin Hub's Digests button opens one card with the same two switches and three slots, set with buttons for an hour earlier or later, a day for Weekly and the 1st, the 15th or the last day for Monthly, each tap saved at once to the same settings as the panel, and when times are shown as UTC, the card says so. A new server starts with all of them on, Daily at 6:00 PM, Weekly on Sunday at 6:00 PM and Monthly on the 1st at 6:00 PM. Users see only the frequencies the Admin has on. **Coming soon**: under Account, Notifications, Coming soon each User ticks its own Daily, Weekly and/or Monthly, and everyone starts on Weekly. It lists the titles Requested on this server that the server has no record of, or holds as unknown, pending or processing, since the last one of its frequency, each with Subscribe, and never says who Requested a title. It leaves out available, partly available, deleted and blocklisted titles and titles the User Requested or Subscribes to, and with the Coming soon switch off nothing sends and its button is hidden. With no zone chosen, Usher uses its TZ setting, or the system's local time when TZ is not set or is not a zone name.
- **Auto-retry of failed Requests**: when a Request fails to download, Usher retries it in Seerr by itself after 1 hour, then 6 hours, then every 24 hours, up to 3 tries by default. The panel's Failed requests page sets 1 to 5 tries and can switch it off. Each try first checks the Request in Seerr and stops quietly once it is no longer failed. The Requester's "failed" DM says when the next try is. The failure after the last try says no more automatic tries will be made, and that it needs the Admin when the failed-download alarm is on. The Admin's failed alarm says auto-retry is on and keeps Retry. After the last try it says auto-retry gave up, also for the Admin's own Request when either that alarm or "Request updates to requesters" is on. Waiting retries are kept across restarts.
- **Notification toggles**: on the Admin Hub's Settings, Messages to Users page, one tap each and saved at once, or on the web admin panel's Messages to Users page, the Admin can turn off six classes of bot DM for everyone: Request updates to Requesters, new-Request notices to the Admin, the failed-download alarm to the Admin, Ticket DMs, availability notices for Subscriptions, and Follow pings.
- **Webhook-driven updates**: Seerr posts to Usher at `/webhook/seerr`, so new comments on a Ticket, resolutions and Request status changes are delivered in Telegram and the close flow stays in sync.
- **Admin web panel** at `/admin`: first-run setup wizard, a Settings overview that shows each connection's status, and a page per topic: the Telegram bot, Seerr and its webhook, Plex, Radarr, Sonarr, Tautulli, SABnzbd, Messages to Users, Alarms, Failed requests, Auto-fix, Tickets, Password, and Backup and restore. Restore, and a backup without a passphrase, each ask for confirmation in a pop-up first. Each connection has a **Test** button, and Usher also tests them once a day.
- Works in DMs or any Telegram group the bot is added to with per-user conversation state (a command ends only the flows of the chat it is sent in; an /issue or /request started in one chat replaces the one left open in another, which then says so instead of acting; /invite runs in the Admin's DM only, so it is never replaced); in a group, only the person a menu was sent to can use its buttons. The Admin Hub is DM-only, and so are the Admin's wider views: in a group the Admin sees the same view a User sees (own Tickets and Requests only, no playback details, no Request for someone, and `/help` without the connection status) but still acts with the Admin's own powers there.
- The Admin also gets a startup health DM, and after an update a What's new DM listing what changed. When the update has notes for Users, the DM shows them under "Users will get:" with Send to users and Don't send. Send runs like a Broadcast under a "🆕 What's new" header to every Linked user except the Admin, and an update the Admin leaves unanswered folds into the next DM. The notes come from the `### For users` section of each release in CHANGELOG.md: at most 3 short bullets per release, and Users get at most 3 in all.

## Commands

The bot's command menu lists the Hubs plus `/help`. A Hub is a command that opens one message of buttons for an area of the bot, and flows started from a Hub normally end with a way back to it. The menu is registered at every startup, so it always matches the code.

| Menu entry | Shown to | What it holds |
|---|---|---|
| `/admin` | the Admin only (first menu entry in the Admin's chat) | **Admin Hub**: Invite, Shares (the Share list), Status, Broadcast, Digests, Settings, and Downloads when SABnzbd is connected. Settings opens Connections and the panel's Messages to Users, Alarms, Failed requests, Auto-fix and Tickets pages in the panel's order, with a link to the panel when the Usher admin page address is set. DM only. |
| `/request` | everyone | **Requests Hub**: New request, My requests, and for the Admin Request for someone (pick a Linked user, then request as them: Seerr applies their permissions and quota; they get one DM that you requested it, plus the Requester DMs, and you keep the Progress card and get no New request DM about it). `/request <title>` skips the Hub and starts a Request for that title. |
| `/discover` | everyone | **Discover Hub**: Search, Trending, Coming this week and My subscriptions, which is left out when the server can send no Subscription message. `/discover <title>` skips the Hub and searches for that title. The Subscriptions page opens from here or from Account, Notifications. For a Linked person it goes back to the Hub it was opened from and, unless opened from Discover, has a button that opens Discover. |
| `/tickets` | everyone | **Tickets Hub**: Report a problem, and My tickets (Open tickets for the Admin). |
| `/account` | everyone | **Account Hub**: Link, or Unlink once linked, Notifications, a menu of Subscriptions, Digest and Coming soon that shows only what the server has on, and Subtitles, the languages to fetch subtitles in, shown only when subtitles are set up on the server. |
| `/help` | everyone | A short guide to the Requests, Discover, Tickets and Account Hubs, leaving out what this server has off or not connected. For the Admin it adds the Admin Hub and, in a DM, the connection status. It ends with a What's new button that shows the latest update notes for Users, when there are any. |

Every command that is not in the menu still works when typed, including the ones that take an argument:

- Everyone: `/link`, `/unlink`, `/issue` (report a problem), `/requests`, `/trending [movies|tv|upcoming]`, `/subscriptions`, `/follows`, `/mystats` (with Tautulli linked).
- Admin only, and only in a DM with the bot: `/invite [email or Plex username]`, `/uninvite <email or username>`, `/status` (connection status). Anyone else gets "Admin only."

## How it works

Usher runs two things in one container:

1. A **Telegram bot** (python-telegram-bot, long-polling, so no inbound Telegram URL is needed).
2. An **HTTP server** (aiohttp) on port **8765** that serves the `/admin` web admin panel and receives Seerr webhooks at `/webhook/seerr`.

Settings saved in the web admin panel live in `/data/settings.json`. On first run, before a Panel account and the required fields exist, Usher starts in **setup-only mode** (just the web admin panel), then restarts into full mode once setup is complete.

## Install (Docker)

Every release publishes a multi-arch (amd64 + arm64) image to Docker Hub and GHCR.

```sh
docker run -d --name usher \
  -p 8765:8765 \
  -v ./data:/data \
  --restart unless-stopped \
  cajunflavoredbob/usher:latest
```

Then do [First-run setup](#first-run-setup).

### Running as a non-root user

The container no longer runs Usher as root. It starts as root only long enough to give `/data` to the user named by `PUID` and `PGID`, then runs Usher as that user. The defaults are `99` and `100`, which are Unraid's `nobody` and `users`. Add `-e PUID=1000 -e PGID=1000` to the `docker run` command to use another user.

**Upgrading:** the first start after the upgrade changes the owner of any file in `/data` that another user owns. That covers files an earlier Usher version wrote as root, so settings, the database and the encryption key keep working. File permissions are not changed. Later starts change nothing when the owner already matches. If files cannot be changed, Usher prints a warning for each of the first five, then a count of the rest, and starts anyway. If you start the container with `--user` or `user:` in compose, Usher skips that step and `/data` must already belong to that user. Setting `PUID=0` keeps the old behaviour of running as root and logs a warning.

`STORE_PATH`, `ENCRYPTION_KEY_PATH` and `PLEX_CLIENT_ID_PATH` pointing outside the data folder are not fixed, so their folders must already belong to `PUID:PGID`.

## Install (Unraid)

Usher is not in Community Applications; the repo ships `unraid-template.xml` instead.

1. Save [`unraid-template.xml`](https://raw.githubusercontent.com/cajunflavoredbob/usher/main/unraid-template.xml) on your server as `/boot/config/plugins/dockerMan/templates-user/my-usher.xml`. Do this for the first install only: Unraid saves the container's settings in that same file, so saving the template there again overwrites them.
2. On the Docker tab, click **Add Container**, then pick **usher** under **User templates**.
3. Set **App Data** (e.g. `/mnt/user/appdata/usher`) and the **Web UI / Webhook Port** (default `8765`). Start the container. The advanced view has **PUID** and **PGID**, which default to `99` and `100`. Leave them unless your appdata belongs to another user. On the first start after an upgrade, Usher changes the owner of existing files in App Data to that user.
4. Do [First-run setup](#first-run-setup).

## Install (docker compose, from source)

```sh
git clone https://github.com/cajunflavoredbob/usher.git
cd usher
docker compose up -d
```

`docker-compose.yml` pulls the published image by default; uncomment `build: .` to build from source instead. You can pre-seed first-run values via environment variables (see [Configuration](#configuration)), but the web admin panel is the source of truth after that.

## First-run setup

1. Open `http://<your-server>:8765/admin`. The first visit creates a one-time setup token and writes it to the logs (and to `/data/setup_token`):
   ```sh
   docker logs usher | grep "setup token"
   ```
2. Enter the setup token and complete the wizard:
   - **Panel account**: the username and password you will sign in to `/admin` with
   - **Telegram bot token** (from `@BotFather`)
   - **Admin Telegram user ID** (DM `@userinfobot`)
   - **Seerr URL** + **API key** (Seerr → Settings → General)

   The container restarts into full mode when setup finishes. Radarr, Sonarr and the other services are set up afterwards on their pages in `/admin`.
3. In `@BotFather` → `/setprivacy` → select your bot → **Disable** (lets the bot see `/issue` in group chats).
4. Configure the Seerr webhook (see [Webhook setup](#webhook-setup)).

## Linking users

Each user DMs the bot once and signs in with Plex, so there are no Seerr or Plex usernames to type:

```
/link
```

The bot walks them through a Plex authorization (desktop opens the auth page; mobile copies an auth link to paste into a browser, with a `plex.tv/link` code fallback). Once approved, Usher signs the user into Seerr with their Plex token and stores the Link in `/data/mappings.sqlite`: the token, encrypted, with the Plex username and account id. After that, `/request`, `/issue` and `/tickets` work in DM or any group the bot is in.

The user's Plex account must be shared into your Seerr instance. If it isn't, the bot says so and offers an Ask for access button that sends the Admin an Access ask. If their Invite is listed as pending, the bot tells them to accept it and try again instead. Unlinking from the Account Hub (or `/unlink`) removes the stored token at any time, after a confirm that says what goes away.

## Example conversation

```
user: /issue
bot:  What movie or show is the issue with? (Reply with the title.)
user: solo
bot:  Pick which one:

      1. 🎬 Solo: A Star Wars Story (2018)
      2. 🎬 Solo (1996)
      [1️⃣] [2️⃣]
      [🛑 Cancel]
user: (taps 1️⃣)
bot:  Selected: Solo: A Star Wars Story (2018)

      What kind of issue?
      [🎥 Video] [🔊 Audio]
      [📝 Subtitles] [❓ Other]
      [🛑 Cancel]
user: (taps Audio)
bot:  Type: 🔊 Audio

      Now briefly describe what's wrong:
user: Audio goes out of sync after about 30 minutes
bot:  Try to auto-fix? This will delete the file, skip this release if it can be identified and trigger a new search.
      (Auto-fixes remaining today: 3)
      [✅ Try auto-fix] [📨 Report to Admin]
user: (taps Try auto-fix)
bot:  Movie: Solo: A Star Wars Story (2018)

      ⚠️ This will delete the current file from disk, skip this release if it can be identified and trigger a new download. Confirm?
      [⚠️ Yes, delete & re-search] [No, report to Admin]
user: (taps Yes)
bot:  ✅ Reported as ticket #14
        🔊 Audio - Solo: A Star Wars Story (2018)
      🔧 Auto-fix: Blocklisted current release, deleted 'Solo: A Star Wars Story' file, and triggered re-search.
      🔔 I'll DM you when the new file finishes downloading (or after 6h timeout).

      Use /tickets to manage it.
```

If an Auto-fix, Redownload or Mark Failed from anyone already ran on the same movie or episode in the last 30 days, the offer instead warns that another Auto-fix may grab the same file, says which Fix ran, how long ago and whether it came back as a repeat, and lists **Report to Admin** first and **Try auto-fix anyway** second. On an Audio Ticket it adds that this Auto-fix will try to skip the release now on disk. Only those three kinds of Fix count for this warning: a later subtitle search, replacement or sync does not hide it. The Subtitle fix choice, described under Subtitle fix above, warns about the newest subtitle Fix on the title in the last 30 days instead, and an Auto-fix does not show there.

## Webhook setup

Usher receives events from Seerr so Ticket comments and resolutions, and Request updates, reach the user in Telegram.

1. In `/admin`, open the **Seerr** page, copy the webhook URL and set it as the URL on Seerr's Settings, Notifications, **Webhook** page. A secret is mandatory and Usher rejects unauthenticated webhook POSTs. The panel never shows a saved secret again, so then click **Generate**, **Copy** the new secret, paste it into Seerr's **Authorization Header** field, and click **Save** on Usher's Seerr page. A refused Save saves nothing on the page and comes back with the secret box blank. If the page refuses the Save with an error line, paste the secret back in (or Generate a new one and paste that into Seerr too), fix what the error names and Save again.
2. On Seerr's webhook page, enable the **Issue Reported**, **Issue Comment**, and **Issue Resolved** events, plus the Request events: Request Pending Approval, Request Approved, Request Automatically Approved, Request Available, Request Declined and Request Processing Failed (Usher handles all of them; leaving one off drops that notification type, and /status lists the missing ones).
3. Use the Seerr page's **Test webhook** button to confirm Usher's receiver accepts the saved secret, then use Seerr's own **Test** button on its webhook page to confirm Seerr can reach Usher with it.

Seerr reaches Usher on its LAN address and port. No public URL is required, but Seerr must be able to reach the Usher port.

When Seerr's webhook carries the request id, the Admin's DM about a pending Request has **Approve** and **Decline** buttons, and the DM about a failed Request has **Retry**. Each tap first checks the Request in Seerr, so a Request already handled there is left alone and the DM says what it is now. With auto-retry on (the default), the failed DM also says when Usher will try again, or after the last try that auto-retry gave up. Both DMs also get an **Open in Seerr** link when a Seerr public URL is configured (`SEERR_PUBLIC_URL`; this link does not fall back to `SEERR_URL`).

## Configuration

Configuration is managed in the `/admin` web admin panel and persisted to `/data/settings.json`. Environment variables only **seed the first run** (and migrate legacy installs); after that the web admin panel wins.

| Setting (env seed) | Required? | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | yes | Bot token from `@BotFather` |
| `ADMIN_TELEGRAM_ID` | yes | Your numeric Telegram user ID (DM `@userinfobot`) |
| `SEERR_URL` | yes | Base URL of your Seerr instance |
| `SEERR_API_KEY` | yes | Seerr → Settings → General → API Key |
| `SEERR_PUBLIC_URL` | no | Public/reverse-proxy URL used in links sent to users (falls back to `SEERR_URL`) |
| `USHER_PUBLIC_URL` | no | URL the startup DM uses to point the Admin back to `/admin`, and the start of the Seerr webhook URL the panel shows. It may carry a path, such as `https://example.com/usher` behind a reverse proxy's path prefix |
| `RADARR_URL` / `RADARR_API_KEY` | no | Enables movie auto-fix when both set |
| `SONARR_URL` / `SONARR_API_KEY` | no | Enables TV auto-fix when both set |
| `ALLOWED_AUTOFIX_TELEGRAM_IDS` | no | Comma-separated Telegram IDs allowed to auto-fix. Defaults to empty, which means nobody (the Admin fixes from the Fix menu). |
| `USHER_WEBHOOK_SECRET` | no | Auto-generated on first run if unset. To put a known value in Seerr, set it here, or generate one on the panel's Seerr page |
| `USHER_ENCRYPTION_KEY` | no | Fernet key for encrypting stored Plex tokens. Unlike the settings above, it is read at every start and never saved: once you set it, keep it set, or every Link stops decrypting. Unset, a key is generated once and kept in `/data/encryption.key` |

Runtime/path overrides: `PUID` and `PGID`, the user the container runs Usher as (default `99` and `100`), `DATA_DIR` (default `/data`), `STORE_PATH` (mappings DB), `WEBHOOK_PORT` (default `8765`), `WEBHOOK_BIND` (default `0.0.0.0`), `TRUSTED_PROXIES` (comma-separated IPs/CIDRs of reverse proxies allowed to set `X-Forwarded-For`/`X-Forwarded-Proto`, unset by default so those headers are ignored).

`TRUSTED_PROXIES` is a first-run default only: it seeds the Trusted Proxies setting once, and after that the panel's Password page owns it.

## How user attribution works

Because users sign in with Plex, Usher authenticates to Seerr **as the user** (via their Plex token) when making Requests, creating Tickets, posting comments, and listing Tickets. Requests and Tickets are therefore attributed to the real Requester or Reporter in Seerr's UI, with no admin-account workaround or message prefixing. The encrypted Plex token never leaves your stack.

## Auto-fix details

- Offered only for Issue types **Video / Audio / Subtitles** (where a re-download might help).
- Offered only to Linked users on the Auto-fix list, which the Admin picks by name on the panel's Auto-fix page. It is never offered to the Admin, who fixes a Ticket from its Fix menu and gets no Auto-fix or Report to Admin when filing one. The Admin's own ID may sit on the list without effect. **Add new Linked users to the Auto-fix list** is off by default and sits on the Auto-fix page in the panel and the bot. With it on, a new Link puts the person on the list and the Admin can still take any one person off later. It adds nobody who linked before it was turned on.
- **Not offered on a title with a 4K copy**, for now: Usher acts on the one Radarr and Sonarr set up on the panel, which may not hold the copy the Reporter watched. When Seerr says the title has a 4K copy, meaning any 4K status but unknown, a Reporter who would otherwise be offered Auto-fix is not offered it: the Ticket is filed for the Admin and the Reporter is told the admin will look at it. The Admin's Fix menu, the confirm of a whole-season or whole-show Fix, the Admin's own Repeat message and the Ask the Admin message, when they carry Mark Failed, add a warning line such as "This title also has a 4K copy. This Fix acts on the copy on 192.0.2.10, the server set up on the panel." In a group chat the line names no address. When the Fix menu or the Repeat message can't read the Ticket, it warns "Couldn't check whether this title also has a 4K copy." instead.
- **Per-user daily limit** of 3 per 24h by default, set on the Auto-fix page. The Admin has no Auto-fix, so it never applies to them.
- Explicit confirmation required before deletion.
- **An Audio Ticket's Auto-fix is a Mark failed**: it blocklists the grab of the file now on disk when Radarr or Sonarr can identify it, deletes the file and searches again, so that wrong-language release is not grabbed again. When the grab cannot be identified nothing is blocklisted, the file is still deleted and searched again, and the Reporter's reply and the Seerr comment say so. If Radarr or Sonarr can't be read or the blocklist call fails, the Auto-fix fails, nothing is deleted and the use is given back. The offer and the confirmation say the release is skipped if it can be identified, and the Admin's new-Ticket DM for an Audio Ticket links the TRaSH guide on language custom formats. A blocklisted release can be removed from the blocklist in Radarr or Sonarr. A Video Auto-fix stays a plain delete and search. On a Subtitles Ticket for one episode or a movie, the Auto-fix fixes the subtitles and leaves the video alone when the subtitle service is connected, and deletes the file and searches otherwise. The use is logged as an Auto-fix, so the daily limit and its refund work as for any Auto-fix.
- For TV: **per-episode only**. A whole-season Ticket, which the bot offers beside one episode, the Specials included, or a whole-show Ticket made in Seerr's own UI is reported to Seerr but never auto-fixed. Only the Admin can Fix one, from the Fix menu: Redownload or Mark failed asks for a confirm that counts the episode files first, such as "This will delete and re-search 10 episode files across 1 season.", then deletes the files and, once one is deleted, searches those episodes and every missing one that is monitored, already aired and has no file. A scope with no file to delete gets a confirm for a search of its missing episodes only, and nothing is deleted. One with no missing episode either is refused. An episode with no file that has not aired, has no air date or is not monitored is not searched or waited on. A whole show covers every season from 1 up and leaves Specials out, and the whole Specials covers only the Specials. A season 0 Ticket with no episode is the Specials or a whole show, so the bot ends a whole-Specials report with the line "[Usher: Specials only]" and keeps its own record of it. A season 0 Ticket it cannot tell apart, such as one made before it marked Specials reports, gets no whole Fix: the Fix menu says to fix it by hand. With the Plex server connected, the run asks Plex for one scan once Sonarr has every file, and finishes only once Plex lists every new file, as a one-episode Fix does. The scan covers the season's folder, or the show's folder for the whole Specials or a whole show, or the whole Library when no folder can be read. When it cannot read which Library the title is in, it asks for no scan and still waits. One Progress card follows the whole run, and, once something is queued or imported, its percent covers every episode in the Fix that Sonarr still lists: an episode whose new file is back counts as done, one still downloading counts at its download's percent, and one not grabbed yet counts as zero, with a count such as "14 of 24 episodes" beside it. The percent does not drop while the bot runs, and after a restart it starts from the last percent painted when the card's last line showed one. While SABnzbd reports none of the Fix's jobs as downloading, its post-processing or importing state replaces the time left, and so does a failed download once every queued job is one SABnzbd knows and all have failed. The subtitle actions stay per episode.
- Usher polls the *arr after triggering and DMs the user when the new file lands (or on timeout).
- If the media isn't managed by Radarr/Sonarr, Usher reports "not in Radarr/Sonarr" without touching the Ticket.
- All auto-fix events are recorded in the `autofix_events` SQLite table.
- **Auto-fix blocklists on a repeat**, off by default and set on the Auto-fix page. When a Reporter's Auto-fix is a Repeat, because it brings back what looks like the same release or an Audio Ticket's file that still lacks the original language, Usher runs Mark Failed once on its own: it blocklists the release it can identify, deletes the file and searches again. It tells the Reporter a different release is being tried and DMs the Admin what it blocklisted. It runs once per Auto-fix, so the retry's own repeat does nothing more, and an Admin's Fix never triggers it. A missing Subtitles language never triggers it either, because the subtitle service may not have fetched yet. Turn it on knowing the risks:
  - A good release can be blocklisted when the download client was at fault.
  - The only available release can be removed.
  - The blocklist grows.

## Files

- `bot/`: the Telegram application package (entry point `python -m bot`): app wiring, Hubs, Request/Ticket/Link flows, Ticket management, webhook handlers, auto-fix poller.
- `webui.py`: the aiohttp web admin panel at `/admin`: setup, the Settings overview and its pages, connection tests, backup/restore.
- `webhook.py`: Seerr webhook receiver (`/webhook/seerr`).
- `seerr.py`, `radarr.py`, `sonarr.py`, `sabnzbd.py`, `tautulli.py`, `plex.py` for plex.tv, `plex_server.py` for the Plex server: API clients.
- `store.py`: SQLite store (encrypted Plex tokens, Links, Subscriptions, auto-fix audit).
- `settings.py`, `const.py`: settings model/persistence and named constants.
- `http_util.py`, `fix_result.py`: API error contracts and retry, auto-fix result types.
- `auth_util.py`, `backup_crypto.py`: admin auth/CSRF/throttle, passphrase-wrapped backups.
- `fsutil.py`, `procutil.py`: crash-safe small-file writes, and the clean-exit/restart-pending helpers shared by the bot and the panel.
- `fix_kinds.py`: the stored names of a Fix's kind and outcome.
- `former_name.py`: the pre-rename names that old settings, environment variables and backups still load under until 1.0.0.
- `_version.py`: the one place the version string lives.
- `scripts/render_assets.cjs`: renders the PNGs in `assets/` from their SVG sources.
- `Dockerfile`, `docker-compose.yml`, `.env.example`, `unraid-template.xml`
- `icon.png` / `icon.svg`: the app icon. `assets/`: the bot's profile photo and welcome picture, each with its SVG source.
- `.github/workflows/`: tests gate releases; images publish to GHCR and Docker Hub on tag.

## Bot profile and welcome screen

At every startup the bot sets its own description (the "What can this bot do?" text a new user sees before tapping Start), its short description (the blurb on its profile page) and its profile photo (`assets/avatar.png`). The photo is uploaded only when the file changed since the last upload, which is tracked in `avatar.sha256` in the data folder; delete that file to force a fresh upload. A failure in any of these is logged and the bot starts anyway.

The welcome picture above the description is the one thing the Bot API can't set. Set it once in BotFather:

1. Open [@BotFather](https://t.me/BotFather), send `/mybots` and pick your bot.
2. Tap **Edit Bot**, then **Edit Description Picture**.
3. Send `assets/welcome.png` (640x360) as a photo.

To change a picture, edit its SVG in `assets/` and render the PNGs again with [resvg](https://github.com/linebender/resvg) (the renderer is not a project dependency):

```bash
npm install --prefix /tmp/resvg @resvg/resvg-js@2.6.2
NODE_PATH=/tmp/resvg/node_modules node scripts/render_assets.cjs
```

## Privacy

- The Telegram side uses long-polling, so no public URL is required.
- Seerr reaches Usher over your LAN for webhooks; nothing needs to be exposed publicly.
- Plex tokens are encrypted at rest (Fernet) in the local SQLite DB.
- Usher talks only to the Telegram API, your Seerr, your *arr stack, SABnzbd, Tautulli and the Plex server itself if you connect them, and plex.tv for Plex sign-in, the Plex server's Shares, invites and online status. Nothing else.

## Securing the admin UI

Usher has no built-in TLS. On the default bind (`0.0.0.0`, plain HTTP) the
admin password and session cookies are readable by anyone on the same network
segment, and Usher logs a startup warning saying so. Recommended setups:

- **Reverse proxy with TLS** (Nginx Proxy Manager, Caddy, Traefik): terminate
  HTTPS at the proxy and add the proxy's IP or CIDR to Trusted Proxies on the
  panel's Password page. A save applies at once, with no restart.
  Usher then trusts `X-Forwarded-For`/`X-Forwarded-Proto` from that proxy, so
  login throttling keys on the real client IP and cookies get the `Secure`
  flag. With Trusted Proxies blank, those headers are ignored (they're
  client-forgeable) and every client behind the proxy looks like one address
  to the login limits. Failed logins from anyone then use up the shared
  allowance (20 failures per 5 minutes) and block further attempts from that
  address. A browser that has signed in before carries a signed known-device
  cookie (180 days, kept across logout; a password change retires it, except in the browser that made the change) and
  keeps working during such a flood, with its own limit of 5 failures per
  5 minutes. A new browser can be locked out until the flood stops, so fill in
  Trusted Proxies.
  Across all addresses together, 100 or more failed logins in 5 minutes from
  browsers without that cookie block every such login until they age out, so
  an attacker spreading guesses over many IPv6 addresses cannot guess freely.
  Only a login that checked the password counts toward this; input refused
  as malformed does not. A browser that signed in before keeps working during
  such a flood; a new browser waits, so an attacker making 100 real guesses
  per 5 minutes can keep new browsers out. Fill in Trusted Proxies so the
  per-address limits see real clients.
  Usher logs a warning once when it sees `X-Forwarded-For` from an address
  that is not in Trusted Proxies. Add the proxy's IP or CIDR there to fix it.
  The `TRUSTED_PROXIES` environment variable only supplies the first value:
  it fills the setting once on first run, or once into settings from an older
  version, and after that the panel's value wins (unless settings.json is
  missing or unreadable and is seeded again).
- **Subdomain or path prefix**: the proxy can serve Usher on its own host,
  such as `https://usher.example.com`, or under a path prefix, such as
  `https://example.com/usher/`. With a prefix, the proxy must strip it
  before passing the request on, so Usher still sees `/admin` and
  `/webhook/seerr`. The panel's links, forms, redirects and Test buttons are
  relative to the page you are on, so it works under any prefix and on direct
  LAN access at the same time, with no setting for the prefix. On the Telegram
  bot page, set the Usher Admin UI URL to the address the browser uses outside
  the proxy, such as `https://example.com/usher`: the startup DM links it,
  and the Seerr page builds the webhook URL from it. Without it, the Seerr
  page builds the webhook URL from the host name in the request, without the
  prefix.
- **Loopback-only**: set `WEBHOOK_BIND=127.0.0.1` and reach the admin UI via
  an SSH tunnel; point Seerr's webhook at the same loopback address. In Docker
  with published ports this makes the port unreachable, so use it only with
  host networking (`--network host`) or with a reverse proxy running on the
  same host as the container.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Can't reach `/admin` | Check the container is up and port `8765` is mapped/reachable; the first visit to `/admin` prints a setup token in the logs and writes it to `/data/setup_token` |
| Bot doesn't respond in groups | `@BotFather` → `/setprivacy` → select bot → **Disable** |
| `/link` fails after Plex approval | Seerr refused the account (401/403): invite them in Seerr first. A timeout or 5xx is an outage: Try again |
| Webhook events not arriving | A secret mismatch, or Seerr can't reach the Usher port. Seerr's webhook **Test** button tells which. For a mismatch, copy the webhook URL from the Seerr page into Seerr first, then Generate a new secret on that page, Copy it, paste it into Seerr's Authorization header and Save |
| Auto-fix not offered | Telegram ID not on the Auto-fix list, Issue type is "Other", or today's limit is hit |
| Auto-fix says "not in Radarr/Sonarr" | The media isn't managed by *arr: add it there first |
| `/status` shows ❌ for a service | Check the URL is reachable from inside the container (use an IP, not `localhost`) |

## License

MIT. See [LICENSE](LICENSE).

## Contributing

Issues and PRs welcome. Keep changes small and focused. Update [CHANGELOG.md](CHANGELOG.md) for user-visible changes.
