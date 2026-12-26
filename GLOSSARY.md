# Usher

A Telegram bot and web admin panel that sit in front of a Plex server and its Seerr request manager, so users can report problems, request titles, and get notified without leaving Telegram.

## People

**Admin**:
The one Telegram account that runs the server. Gets admin DMs, bypasses limits, and can use admin-only commands.
_Avoid_: owner, operator

**Panel account**:
The username and password that sign in to the web admin panel. Separate from the Admin's Telegram identity even when the same person holds both.
_Avoid_: admin account, admin login

**User**:
A Telegram person talking to the bot.
_Avoid_: member, subscriber, chat

**Linked user**:
A User with a Link, so the bot can act for them in Seerr.

**Reporter**:
The User who opened a Ticket.

**Requester**:
The User who made a Request.

**Link**:
The tie between a User's Telegram account and their Plex sign-in, which lets the bot act as them in Seerr.
_Avoid_: mapping, binding

**Relink**:
Signing in again after a Link's Plex sign-in stops working.

## Plex access

**Library**:
A section of the Plex server, the unit a Share grants.
_Avoid_: section, Seerr library (say "known to Seerr" instead)

**Share**:
A person's access to chosen Libraries on the Plex server. Only the Admin creates or removes one.
_Avoid_: provisioning, friend

**Invite**:
A Share the recipient has not accepted yet.

**Uninvite**:
Removing a Share, pending or accepted.
_Avoid_: unshare

**Expiry**:
The date after which the bot Uninvites a Share by itself. The Admin sets it while sending an Invite or from the Share's view; a Share without one never ends on its own. A pending Invite can have one too.

**Access ask**:
A stranger's request, sent through the bot, for the Admin to Invite them. It comes from the Link flow when Seerr rejects the person's Plex sign-in, and is open until the Admin sends the Invite from the ask or ignores it, or it is deleted once it is more than 30 days old. It also closes with no new Invite when the Admin taps its first button and a Share is already listed for that account, or when Plex refuses the Invite as already shared. It is offered only after Seerr refuses a User's Plex account, never to the Admin, never on an outage, and not while their Invite is listed as pending.

**Broadcast**:
A plain-text message the Admin sends from the Admin Hub to every Linked user except themselves, under a "From the Admin" header. It is sent as a job that records each recipient as sent or failed, so a restart resumes it without repeats.

**What's new**:
The Admin's DM after an update, listing the headlines of the Added, Changed, Deprecated, Removed, Fixed, Security and Migration entries in CHANGELOG.md since the version the Admin last heard about, cut to fit one message. When those releases have a `### For users` section it adds "Users will get:" with at most 3 of those bullets, newest release first, and two buttons, Send to users and Don't send. Send to users runs the Broadcast job under a "🆕 What's new" header, as HTML, to the same Linked users except the Admin. Don't send makes sure Users never get those notes. Two saved versions track it: the one the Admin was told about and the one Users were last sent or skipped up to.

## Tickets

**Ticket**:
A User's report of a problem with a title, tracked until it is closed.
_Avoid_: issue (for the report itself)

**Issue type**:
The kind of problem a Ticket describes: Video, Audio, Subtitles, or Other.

**Scope**:
The part of a show a Ticket covers: one episode, one season, the Specials, or all seasons. The bot itself offers one episode or a whole season, the Specials included, and has no all-seasons button; a whole-show Ticket is made in Seerr's own UI. A season 0 Ticket with no episode is the Specials or a whole show, so the bot ends a whole-Specials report with the line "[Usher: Specials only]" and tries to record it, and reads either to tell the two apart.

**Reminder**:
The message Usher sends about an open Ticket with no Auto-fix, once at the Follow-up delay and once at the Auto-close age, to whoever owes the next reply. A Ticket already past both gets only one. When the Reporter, anyone else or no one has commented last, or Usher can't tell, that is the Admin, by DM. When the Admin commented last, that is the Reporter: a comment on the Ticket made as the Admin, and a DM too when the Reporter is linked, both with the Reminder text the Admin sets on the panel's Tickets page. The text can hold `{title}`, and an empty text means the default, which names the Ticket's title. The Reporter's DM has Reply, Close and History buttons. The Admin's own Tickets get none. A Ticket with an Auto-fix asks the Reporter whether it works now instead, in the Reporter's private chat even when the Ticket was filed in a group.
_Avoid_: nudge

**Fix**:
Replacing a bad file named in a Ticket. The Admin can also Fix a whole season, the whole Specials or a whole show: Redownload or Mark failed first shows a confirm with the count of episode files, then deletes the files and, once one is deleted, searches those episodes and every missing one that is monitored, already aired and has no file, with one Progress card for the run. A scope with no file to delete gets a confirm for a search of its missing episodes, and nothing is deleted. One with no missing episode either is refused. An episode with no file that has not aired, has no air date or is not monitored is not searched or waited on. Try again after a failed search runs Redownload again. Specials are left out of a whole show. A season 0 Ticket the bot cannot tell apart as the Specials or a whole show, such as one made before it marked Specials reports, gets no whole Fix, only a line saying to fix it by hand.

**Redownload**:
A Fix that deletes the file and searches for it again.

**Mark failed**:
A Fix that blocklists the current release (when one is found), deletes the file, then searches again.

**Auto-fix**:
A Fix the Reporter starts themselves on one episode or movie, allowed by the Admin's Auto-fix list or Allow all users, and by the daily limit unless it is Unlimited: a Redownload, a Mark failed on an Audio Ticket, or, on a Subtitles Ticket for one episode or a movie, a Subtitle fix when the subtitle service is connected and a Redownload otherwise. On an Audio Ticket the release on disk is skipped if it can be identified, so it is not grabbed again. The Admin approved Users triggering a blocklist this way for Audio Tickets only. The Admin has no Auto-fix: they fix a Ticket, their own included, from its Fix menu, and are offered no Auto-fix or Report to Admin when they file one. For now, a title Seerr says has a 4K copy gets no Auto-fix offer: its Ticket goes to the Admin, whose Fix menu names the server the Fix acts on.
_Avoid_: self-fix, re-search

**Auto-fix list**:
The Linked users the Admin lets use Auto-fix, held as their Telegram IDs. The Admin picks them by name on the panel's Auto-fix page, where a Linked user with no display name shows as `User` and their Seerr number, and in the bot's Settings, Auto-fix page. Only Linked users can be added. An ID on the list whose person is no longer a Linked user stays on it, is shown on the panel's Auto-fix page as no longer Linked, and leaves when the Admin unticks it there or taps Remove no longer Linked in the bot's picker, which takes off every such ID at once and keeps the Linked ones. The Admin can also switch one person on or off from their Share card in the bot, which has the button only when the Share's Plex username is on a Link. Allow all users lets everyone use Auto-fix and leaves the list as it is. Add new Linked users to the Auto-fix list, off by default and set on the same two pages, puts a person's Telegram ID on the list when they complete a new Link, so the Admin can still take any one person off later. It adds nobody who linked before it was turned on, and a person who unlinks and links again is added again. Signing in again on a Link that already exists adds no one.

**Repeat**:
A finished Fix whose replacement looks like it did not fix the problem, for one of two reasons. Same release: it looks like the same release as the file it replaced. The bot compares release name, or else group, quality and size. Language: on an Audio Ticket the new file's audio lacks the title's original language, or on a Subtitles Ticket the new file has none of the Reporter's Subtitle languages, built in or separate in Bazarr. The message names it, such as "no English audio". Either reason counts, whatever the other says. A Repeat is a hint, not proof. A wanted language Usher does not know, an unknown original language or audio track, or an unreadable service is never a reason. A Repeat for a missing subtitle never blocklists, because the subtitle service may not have fetched yet, though it still refunds and offers Ask the Admin.

**Stuck download**:
A download Usher started, for a Request or a Ticket's Fix, that has finished but that the server will not add to the library without the Admin. The Requester is told it waits on the Admin, on their Progress card, or by one DM when the Admin made the Request for them. The Reporter of a Ticket the Admin Fixes is not told. The Admin can import it, or remove it, block that release and search again. The Request's card says it is downloaded and waiting for Plex, or that part of it is imported, when the app's history holds an import of the stuck download. When the card has no stuck download id and no Stuck row is stored, any import of the Request counts. When the history holds none, the card says the bot is looking for another release. Downloads the server starts on its own, such as upgrades and new episodes, never count.
_Avoid_: manual interaction, stuck file, stuck import

**Ask the Admin**:
A Reporter's one-tap request, after a Repeat or a comment, that the Admin try a different release. The bot sends the Admin a DM with Mark Failed first, once per Ticket. On a subtitle Ticket, one with a subtitle fix row, the wording is about the subtitles instead, and the DM has no Mark Failed button.

**Auto-fix blocklists on a repeat**:
An Admin setting, off by default, that makes the bot run Mark Failed once by itself when a Reporter's Auto-fix is a Repeat. The retry is marked so its own Repeat never triggers it again.

## Subtitles

**Subtitle language**:
A language a Linked user has chosen for subtitles. A User may choose several, or None. Chosen on the Account Hub's Subtitles card, from the languages enabled in Bazarr. Until a User taps a language or None on their Subtitles card they have the Admin's Default for users. Unlink, once confirmed, deletes them.

**Default for users**:
The one Subtitle language, or none, every User has until they tap a language or None on their Subtitles card. Set by the Admin on the panel's Bazarr page. A User who picks None keeps None.

**Always get**:
Subtitle languages the Admin sets for every title, whoever asked. Added to a title on each Request or Subscribe, and given to titles that have no language profile, up to 200 of each kind in a pass. May be empty.

**Title languages**:
What Usher adds to a title's language profile in Bazarr on a Request or Subscribe: the User's Subtitle languages plus Always get. Add only, never a removal, and never changed later when the User changes their languages. Usher keeps each title's languages, and every 6 hours a pass tries up to 100 saved titles, least recently tried first, and adds any language a title's profile lacks, so a title Bazarr does not list yet gets them once it does, and a language removed by hand in Bazarr comes back when its title's turn comes.

**Tracked title**:
A movie or show a User Requested or has a Subscription to, whatever their notice settings. The Subtitle fetch covers Tracked titles.

**Subtitle fetch**:
Usher asking Bazarr ahead of time for the missing Subtitle languages of every Tracked title, so subtitles are usually there before the User presses play. Only the Admin's Bazarr connection and its "Fetch subtitles for tracked titles" setting turn it on. The same 6-hourly job also adds any saved Title language a title's profile lacks and works through titles with no profile, up to 200 of each kind in a pass, whatever that setting says.

**Subtitle fix**:
A Fix through Bazarr that leaves the video file alone: search for a subtitle, replace the current one, or re-time it. On a Subtitles Ticket the Reporter picks them as "No subtitles", "Wrong subtitles" and "Out of sync". Replacing and re-timing need a separate subtitle file in the language. It takes a daily-limit slot like an Auto-fix and is logged as a subtitle search, subtitle replace or subtitle sync. The Admin runs the same three from the Fix menu as Search, Replace and Sync subtitles, with no daily limit.
_Avoid_: Redownload, which deletes the video

## Requests and notifications

**Request**:
A Linked user's ask for a movie or show, made in Seerr as that user.

**Subscription**:
A Linked user's or the Admin's ask to be told about a title. For a movie, once when it arrives. For a show, when it arrives and about each new episode after, until they Unsubscribe. The button is Subscribe, and Users see no other word for it. Episodes that land together arrive as one ping with a Watch now button. A show's arrival is told once: whichever of the arrival message and the episode ping goes first covers the other for that person, the episodes recorded up to an hour after "Now available", and any before it, counting as part of that arrival.
_Avoid_: Follow and Unfollow in anything a User sees, watch, availability watch, track

**Title page**:
The message a tap on a title opens: its poster, its details and the button that fits the title's state. A title nobody has asked for offers Request. A title on its way offers Subscribe, and a movie on its way also Request in 4K for a User allowed 4K while the 4K copy is not requested or available. Subscribe is left out for a movie the User Requested themselves, other than in 4K only, while Request updates to requesters is on: its page says they will be told when it arrives. A show that is here offers Subscribe. A show that is here or on its way also offers Request remaining seasons when a season is left, and Pick seasons, which opens the season picker with only the seasons not yet here or requested, when two or more are left. A User whose season limit is smaller than the seasons left is offered Pick seasons only. A movie that is here offers Watch now when it has a link, plus Request in 4K for a User allowed 4K while the 4K copy is not requested or available. A title that can't be requested offers neither Request nor Subscribe. Unsubscribe shows whenever the User is subscribed. More like this, Dismiss and, for a User with a Link, Plex watchlist sit under these buttons. A number in the current /request or Discover search results, a number in a Trending, category, genre or More like this list, a number in Coming this week, and a details button in a Digest or Coming soon open this page.
_Avoid_: detail card, info card, in anything a User sees

**Notifications**:
The menu under Account's Notifications button. It lists Subscriptions, Digest and Coming soon, hides whatever the server has off, and says there is nothing to set when it has everything off. The Subscriptions page is one list of a User's Subscriptions with a remove button each, and holds the Automatic subscriptions switch when the server has a watch stats connection and the person is Linked. The Digest page has a tick for each frequency the Admin has on, each with its schedule in plain words, and a choice of 5, 10 or 20 titles per message, which Coming soon shares, and every User starts with Weekly ticked and 10 titles. The Coming soon page is the same with its own ticks, apart from the Digest's.
_Avoid_: Notices

**Tick**:
A User's choice of one frequency, made on the Digest page or, for Coming soon, on its own page: Daily, Weekly or Monthly, each on or off. The two pages keep separate Ticks. It is the User's own, apart from the Admin's switch, which turns a frequency on or off for everyone.
_Avoid_: switch, for a User's choice

**Digest**:
A message listing the new movies and new shows added to the server since the last Digest of its slot. A movie counts when its first import falls in the period. A show counts only when its first import falls in the period and every episode file the server holds for it was added with that first import, give or take a few minutes, or later, never after the period ends, so a new season or new episodes of a show already there never count, and a show the download system cannot be asked about is left out. Each User's Digest also leaves out the titles they Subscribe to, a title they were already told about on arrival and the titles they Requested themselves. It ranks the rest by the movie database's popularity number, highest first and ties by title, and lists up to the User's choice of 5, 10 or 20 titles per message, 10 until they choose, counting the rest as "and N more". Each title has Watch now, or a details button when there is no link, and each show has Subscribe. An empty period, or nothing left for a User, sends nothing. The first Digest a User is sent opens with a short intro: what the Digest is, the schedule lines of the frequencies the Admin offers, and a line saying it can be changed any time in /account, Notifications. It carries one Notification settings button that opens their Notifications menu. The intro is shown once per User, only once a Digest has really gone out, and later Digests have no settings button. No Digest has a turn-this-off button. A slot's first send covers its natural length: 1 day, 7 days or one month. Only Linked users get it, and only those who ticked that slot. The Admin sets when it goes: Digest and Coming soon share three slots: Daily at an hour, Weekly on a day of the week at an hour, and Monthly at the start, middle or end of the month, meaning the 1st, the 15th or the last day, at an hour. Each slot has its own on/off, and the Digest and Coming soon each have one too. The Admin sets all of it on the panel's Messages to Users page or on the Admin Hub's Digests card, which save to the same settings.
_Avoid_: newsletter, summary

**Time zone**:
The Admin's chosen zone, picked on the panel's Messages to Users page, for the Digest schedule hours, the episode days in Coming this week, the panel's tested times, the Played date and older Request or Ticket dates, Share Expiry dates and the backup names. The Digest's and Coming soon's Daily, Weekly and Monthly slots, which use the same schedule hours, are read in it. Log times, Tautulli query dates and movie release days are not in it. When none is chosen, the container's own zone is used.

**Coming soon**:
A message listing the titles Requested on this server that are not on it yet, so a User can Subscribe to the ones they want. It lists the Requests made since the last Coming soon of its slot that are still pending or approved, for a title the server has no record of or holds as unknown, pending or processing. A title that is available, partly available, deleted or blocklisted is left out, so a new season of a show already partly there never counts, and so is a title the request service cannot be asked about. Each User's message leaves out the titles they Requested or Subscribe to and a title they were already told about on arrival. It never says who Requested a title, ranks the rest by the movie database's popularity number, highest first and ties by title, and lists up to the User's choice of 5, 10 or 20 titles, the same number as the Digest, counting the rest as "and N more". Each title has a details button and Subscribe. A Request made exactly at the last send time belongs to the next one. An empty period, or nothing left for a User, sends nothing. The first Coming soon a User is sent opens with the same kind of intro as the Digest's, with one Notification settings button, shown once per User. Later ones have no settings button. Every User starts with Weekly ticked, and the ticks are the User's own, apart from the Digest's. The Admin has an on/off switch for it on the panel's Messages to Users page, and it shares the Digest's Daily, Weekly and Monthly slots, each with its own sent mark.

## Chat

**Hub**:
A command in the bot's menu that opens one message of buttons for an area of the bot, such as requests, Discover, Tickets, the Link, or the Admin's tools. Every flow started from a Hub ends with a way back to it.
_Avoid_: menu (the command list itself), panel (the web admin panel)

**Discover**:
The Hub for finding a title and Subscribing to it, opened by /discover. It holds Search, Trending, Coming this week and My subscriptions, which is left out when the server can send no Subscription message. /discover followed by a title searches at once. Its Search is New request's search and results, worded for Discover, and ends back at Discover. A number in a search, Trending, category, genre, More like this or Coming this week list opens the title's page. The Requests Hub keeps New request, My requests and, for the Admin, Request for someone.
_Avoid_: Browse, Explore

**Settings**:
The Admin Hub's Settings button and the menu it opens: a Connections page for the panel's Connections group, the panel's "What Usher does" pages, which are Messages to Users, Alarms, Failed requests, Auto-fix and Tickets, in the panel's names and order, and a link to the panel for keys and connection setup that shows only when the Usher admin page address is set. Each page is one card of fields that save at once to the same settings the panel edits. Digests is its own Admin Hub button, not a Settings page. The Connections page holds only the options that are not keys or addresses: inactive Share days, the download queue boost, subtitle fetch and its searches per pass. Each shows only while its connection has an address and a key. With none set up the page says so, and links to the panel when the Usher admin page address is set and Telegram accepts the link.
_Avoid_: options, preferences

**Progress card**:
A bot message that edits itself in place as a Request or fix moves along.
_Avoid_: morphing card, request watch
