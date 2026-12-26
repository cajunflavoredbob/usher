# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

A release's `### For users` section is what Users get in the What's new message, so keep it short: at most 3 bullets, each one sentence of at most 100 characters, about a new feature or a change a User has to know about. Bug fixes and small wording changes stay out. The Admin sees them in the sections above. A release with nothing like that has no `### For users` section. Write in plain User words: no backend service names, and Subscribe, never Follow. Tests hold every section, `## [Unreleased]` included, to at most 3 bullets of at most 100 characters, with no backend service names and no Follow.

## [Unreleased]

### Changed

- **Pick seasons on a show's page**: a show on its way or partly here with two or more seasons left now offers Pick seasons, which follows Request remaining seasons, each on its own row, on its title page and on its available notice. It opens the season picker with only the seasons not yet here or requested, and the same confirm, 4K choice and submit a new show uses. A User whose season limit is smaller than the seasons left is no longer offered Request remaining seasons, which could only fail, and sees only Pick seasons. When a Request is refused because it asks for more seasons than the limit allows, the reply says its limit and that it can never fit, instead of saying the limit frees up.
- **A Ticket on a title with a 4K copy waits for the Admin**: until Usher knows each Radarr and Sonarr Seerr has, a Fix acts on the one set up on the panel, which may not hold the copy the Reporter watched. So when Seerr says the title has a 4K copy (any 4K status but unknown), a Reporter who may Auto-fix is not offered it: the Ticket is filed for the Admin and the Reporter is told the admin will look at it. With the title's Radarr or Sonarr connected, the Admin's Fix menu and the confirm of a whole-season or whole-show Fix add a line saying the title also has a 4K copy and naming the server the Fix acts on, and so do the Admin's own Repeat message and the Ask the Admin message when they carry Mark Failed. The server is named by its address's host, or with no address in a group chat. When the Fix menu or the Repeat message can't read the Ticket, the line says the 4K check couldn't be made. Titles with no 4K copy work as before, apart from that line when the Ticket can't be read.

### Fixed

- **A Fix on a Specials Ticket acts on the Specials only**: A season 0 Ticket with no episode can be the Specials or a whole show, so a whole-Specials report now ends with the line "[Usher: Specials only]" in the Ticket's own message, and the bot also tries to record each Specials Ticket it files. Either one marks the Ticket as the Specials, so a lost Seerr answer, a failed local write or a restored backup no longer turns it into a whole show. The Admin's Fix menu and confirm on a whole-Specials Ticket name the Specials and count only their files, and Redownload and Mark Failed delete, blocklist and search only Specials episodes. Before, the Fix took every season except the Specials. A season 0 Ticket with no episode, made in Seerr at least an hour after Usher began recording Specials Tickets, whose report Seerr returns with no mark, and for which Usher's store can be read and holds no Specials record and no follow-up record, is still a whole-show Fix. One Usher cannot tell apart, such as a Ticket filed before this change, or one with no record whose report Seerr did not return, gets no whole-scope Fix: the Fix menu and the Fix say it could be about the Specials or the whole show and to fix it by hand. The mark line is left out wherever the bot shows the report. The report receipt, the Admin's Ticket card and the Ticket list (for a recorded Ticket) end a whole-Specials Ticket's title with "- Specials". The Admin's new-Ticket, comment and resolved messages and Ask the Admin name the whole Specials as "Specials" and one Specials episode as "Specials, Episode N", where they said "All seasons"; a new-Ticket message with no season in it reads the Ticket's scope from Seerr. A season 0 Ticket with no episode that can't be told apart reads "Specials or all seasons". The Admin's playback line for a whole-Specials Ticket shows the Reporter's newest Specials play, not the newest play of any season.
- **A Fix completes when Plex lists the title again under a new id**: when Plex drops a title after the Fix deletes its file and lists the new file as a new item, Usher now looks for the title again by its guid when the old id stops answering, instead of waiting only on the old id. The match is exact: its Plex guid first, then another guid Plex listed for it (a legacy agent's included), or the TMDb id from Seerr's record (for a show, its TVDb id too). A title is never matched by name. While no item it found lists the new file, Usher searches again, at most once a minute, a failed search included. When Plex already had no item under the id when the Fix started, the Fix searches every Library of that kind, and asks for a scan of each one Plex listed at that moment; a Library that fails to answer does not lose what the others found.
- **The Unraid install steps no longer use a removed field**: the README used a Template Repositories field Unraid removed in 6.10.0. It now has the template saved in the user templates folder.
- **The Unraid template's text is brought forward**: its description covers requests, Tickets, auto-fix and invites, its change notes run to v0.32.0, and it says only a backup with a passphrase is encrypted.
- **A new show is no longer dropped because the poll recorded it minutes after its import**: a show counted as new only when its files were at most 10 minutes older than the moment the 15-minute poll recorded it, so a show recorded more than 10 minutes after its files were added never appeared in any Digest. The check now goes by the earliest import time Usher has stored for the show, when that is at most a day older than the first record. The Digest period still goes by when the episode was recorded, so nothing lands in a Digest already sent, and an old show Plex lists again stays out.
- **A new title upgraded before Usher reads it, within a day of its first import, is still new**: with Tautulli linked, a new title upgraded more than 10 minutes after its first import, before Usher read it, was taken for an old one, so it got no new-episode message and was missing from the Digest. An earlier import now makes a title old only when the title's first import is more than a day before the poll.
- **Request on an older confirm no longer files a different show**: in one search, each title taken to its season picker gets a stamp of its own, each confirm gets another, and their buttons carry them. A season, Done or Request tap on an older picker or confirm files nothing; when the open step is the same kind (picker or confirm) and the message is still among the last three menus, it says "That menu is out of date: use the newest one." The search list keeps working after several titles are opened from it.
- **A picker or confirm overtaken while it loads is not sent**: when Request is tapped on another show's page while a season picker waits on Seerr, or a number on the list or Done again is tapped while a confirm waits, the older one is not sent. When the search itself ended meanwhile because another Request was filed, the picker says the menu is out of date instead. The confirm files exactly the title and seasons it names, even when a season is tapped just after Done.
- **A second movie Request tapped while a movie is being filed is told why**: while a movie filed from its title page is still being sent, Request on another movie's page, or Request in 4K after Request on the same page, now says the other Request is still being sent and to search again with /request once it is, instead of doing nothing without a word. The same show with other seasons counts as a different Request here.
- **Watch history is matched by Plex account, not by name**: `/mystats`, automatic Subscriptions, the transcode tip and the Admin's playback lines took the first Tautulli user with a Linked User's Plex username, so a shared name, an inactive user or a renamed account could show or act on someone else's history. `/link` now saves the Plex account id, which 0.12.0 had stopped reading, and history is matched on it. A Link made before this has the id read from its sign-in token. When plex.tv cannot be reached or is failing for the moment (a connection error, no answer within 3 seconds, or an HTTP 408, 429, 500, 502, 503 or 504 reply), the username is used only if exactly one active Tautulli user has it and that user's id is not saved on another Link. A token that plex.tv refuses, or that is missing or cannot be decrypted, gives no name match, so nothing is shown. A Reporter with no Link is matched as before.
- **Popular here this week opens full title pages**: each title is now read from the request service before the list is shown, so its page has the poster, status and rating and the right buttons (Watch now for a movie that is here, Subscribe for a show that is here, no Request for a title already here). A title with no TMDb id, or one the service cannot find or read, is left out of the list, and a line shows the title's status when it has one.
- **A title keeps its subtitle languages**: Usher now keeps the subtitle languages asked for each title for good, every 6 hours a pass tries up to 100 saved titles, least recently tried first, and adds any language a title's Bazarr profile lacks. A movie whose file was replaced gets its languages back, and a movie that waits more than 14 days for its file still gets them, because they are no longer dropped after 14 days. A language removed by hand in Bazarr comes back when its title's turn comes in a pass. Up to 1000 saved languages are kept, and past that titles whose languages are already added are dropped first, then the oldest, with a log line.
- **Subtitle languages on titles work with Bazarr 1.6.3 and later**: Bazarr refused every language profile Usher wrote once an enhanced profile (the kind its page makes) existed, so titles got no languages and nothing said so. Usher now sends enhanced profiles back in the grouped form Bazarr takes and writes its own in the form the table uses, or with no profile yet, in the form the running Bazarr's version takes. A profile Usher makes drops the title's cutoff and puts a language held in an either-or group in a group of its own, so Bazarr looks for every added language, and the subtitle fetch no longer skips a language the cutoff or such a group lets Bazarr stop before. A profile made on Bazarr's page is reused instead of copied, and a refused profile save logs a warning with its status.
- **A slow video file delete in a Fix is waited out**: the delete is resent only after a connect failure or a 429, and when its answer is slow Usher checks for the file every 5 seconds for up to 5 minutes by the clock and searches once it is gone (a whole season or show searches once, after every file has been tried). A file Usher couldn't see gone after 5 minutes is reported that way, with no search started for it.
- **A file Usher couldn't see gone gets no second delete for a while**: for 30 minutes, unless Usher restarts, another Fix or Blocklist on repeat on that file sends no delete for it, checks for up to 5 minutes whether it is gone, and carries on if it is.
- **A settings save during a slow delete no longer breaks the Fix**: the old connection stays open until the Fix ends.
- **A lost answer to Mark Failed's blocklist step is checked**: Usher looks in the title's history for up to a minute and carries on when the release was marked failed.
- **A refused delete on a one-file Fix that blocklisted nothing says nothing was changed**: an Auto-fix then gives the daily use back, and a whole season or show whose deletes were all refused, with nothing blocklisted, says so too.
- **A Fix result says "deleted" only when a file was deleted**: a Fix that searches for a title with no file says there was no file to delete, and a Blocklist on repeat whose file Usher couldn't see gone tells the Admin so, and tells the Reporter it asked for the file to be removed.
- **What's new lists more kinds of change**: the Admin's message now lists Deprecated, Removed, Security and Migration entries, and no longer shows backticks.
- **The tests fail when the current version lacks usable What's new notes**: no section for it, no headline in it, or a misspelt or indented heading under it or under Unreleased is caught.
- **A person with a pending Invite is told to accept it**: anyone but the Admin whose sign-in is refused is told to accept their Invite in Plex: instead of Ask for access when the Invite is listed as pending, and alongside it otherwise.
- **An Access ask can be finished when a Share is already there**: an Access ask for a pending Invite has Tell them to accept in place of Approve. Tapping Approve or Tell them to accept when a Share is already listed, or having Plex refuse the Invite as already shared, closes the ask and messages the person.
- **A whole-season Fix can be run again after its search failed**: when no episode in the season (or the Specials, or the whole show) has a file, Redownload and Mark failed now confirm and run a search of the missing ones, delete nothing and blocklist nothing. Before, the Fix answered "nothing to delete" and the search had to be started by hand. A whole-scope Fix that deletes files now also searches the missing episodes (monitored, already aired, with no file), so Try again after a partly failed run searches the missing episodes, those deleted the first time included, and the result says how many of them had no file. An episode with no file that has not aired yet or is not monitored is not searched or waited on, so a Fix on a season still airing can complete, and a scope with nothing to delete and nothing missing is refused.
- **A search that fails after a delete says the file is gone**: the result says the file was deleted (or the release blocklisted) and that no search started, or that it may not have started when no answer came. The Admin's Progress card adds "The search must be started again: tap Try again." (on a whole season, that Try again runs Redownload again and what it deletes and searches) with a Try again button that runs Redownload, in a new message, so the card keeps its result. A failed search with nothing deleted or blocklisted is now a failed Fix.
- **Whole-season results fit one message and count right**: at most 30 episode codes and 3 reasons are named, then a count of the rest, and the Progress card cuts any text that is still too long. Results keep the blocklist count and the failed episodes when the search fails, count each blocklisted release, name the files whose release was not found, and no longer say "couldn't identify a release" when a blocklist failed. Reasons no longer sit in doubled brackets.
- **Clearer wording around a Fix**: the Admin's note on a Reporter's Auto-fix whose search failed says Usher could not confirm a fresh download was started. The Admin's message for a Blocklist on repeat whose file was not seen gone no longer says Auto-fix "asked to delete" a file. The completion-message failure on a Progress card is its own sentence. The question to the Reporter after a whole-season Fix now says how many episodes got a new file, not that they were all replaced.
- **A Wrong subtitles fix is done only when a subtitle file in the language is listed and either a file is new or the history shows a new download**: a new subtitle file in the language now finishes the fix whether or not it is marked hearing-impaired, and each download is counted once, so a season pack's shared subtitle no longer reports "complete" with no file. It is not done while no separate subtitle file in the language is listed.
- **Wrong subtitles acts on a hand-uploaded subtitle**: when the newest record for the subtitle file is a hand upload, that file is deleted and searched for again instead of an older download being blacklisted.
- **A refused Save says which typed secrets were not saved**: when a settings page refuses a Save with an error line, the line now names each typed key, bot token or webhook secret that was dropped and says to type it again, names a bot token it refused as refused, and names a ticked "Remove the saved key" box to tick again. The page still never shows a secret.
- **A Save that leaves a connection Not set up says so**: the result names the connection and its two fields, for example "Saved. Not set up: the Plex connection needs both a Plex server address and a Plex token, so nothing was Tested." instead of a plain "Saved.".
- **A newly typed key beats a ticked "Remove the saved key" box**: typing a new key and ticking the box now saves the new key instead of removing the key, and the Radarr, Sonarr and Bazarr Test buttons use the typed key too.
- **The Seerr page's webhook steps can be followed in order**: the page and README now say to copy the URL into Seerr first, then Generate a secret, Copy it, paste it into Seerr and Save in Usher, and what to do when the Save is refused.
- **A report's Auto-fix acts on the show the report names**: in /issue, a show's season lookup that finishes after another title on the list was tapped, a newer search or report started, or the report was cancelled or timed out, now changes nothing and says nothing, failed or not. The Auto-fix offer is no longer sent when a new /issue in the same chat replaced the report while the transcode tip was looked up. Before, tapping one show and then another while the first lookup was slower filed the Ticket on the second show but deleted and searched the first show's episode. The Auto-fix confirm now names the show, season and episode.
- **An older /issue search that finishes last no longer replaces the newer list**: a search overtaken by a newer search or report, or cancelled, while it runs is dropped without a word, and a failed one no longer ends the newer report.

### For users

- A show that is partly here now has a Pick seasons button to request just the seasons you choose.
- Reports on some titles now go straight to the admin instead of offering Auto-fix.

## [0.32.0] - 2026-12-22

### Added

- **Time zone in the bot's Settings**: the Admin Hub's Settings, Messages to Users page has a Time zone button. Its card says which zone is in use and where it comes from, as the panel does. Type a city, such as Chicago or Europe/London, and a name that matches one zone is saved at once. A name that matches several comes back as buttons, at most 8, with a line asking for a longer name when there are more. One that matches none is said so. Same as the container clears the saved zone. It is the panel's setting, so a change in either place shows in the other and applies without a restart.

### Changed

- **What's new for Users is shorter**: Users get at most 3 short notes in all, newest release first, with no version numbers over them.

### Fixed

- **The Digest and Coming soon work when no time zone is set**: with no zone chosen in the panel and TZ unset or not a zone name, they ran on a time with no zone and failed when comparing it with stored times, so Coming soon never sent and the Digest sent nothing when a show was new. They now run on the system's own zone, following its daylight saving date by date. The Digests card and the schedule lines name that zone, not "UTC", when the system clock is not on UTC.

## [0.31.2] - 2026-12-21

### Fixed

- **Stuck download messages name the right person and say what happened**: after a Stuck download moves to another card, the Ping and /status name the new holder. When the Fix or Request that watched it ends, the Admin reads "Cleared" only if the queue shows the download gone or no longer blocked. Otherwise the message says it is no longer watched and may still be stuck.
- **Remove on a Stuck download is not followed by a "Cleared" message**: no "Cleared" or new Stuck message comes for a download the Admin just removed, unless the bot restarts in between. A successful tap also shows only its outcome, without the earlier "already running" or "files changed" note.
- **The Admin's own messages speak to the Admin**: the Plex notes in Status say "you", the notice that closes the Admin's own unanswered Ticket no longer points to /issue, and the /tickets menu entry says it lists every open Ticket.
- **The restart message asks for a Link only when the Admin has no Link with a Plex sign-in**: it then says that Tickets, Invite and Shares need it.
- **No message about a Ticket close or comment you just made in the bot**: the person who closed or commented gets no "resolved" or "New comment" message about it. One made outside the bot still sends it.
- **A group no longer shows the admin panel address when Seerr is not set up**.
- **The Subscriptions page checks the Link**: a person who is not Linked and has no Subscriptions is told to link Plex first. One who still has Subscriptions keeps the list to Unsubscribe from, without the Automatic subscriptions switch. /help leaves Notifications out of the Account line for someone who is not Linked.
- **Auto-fix messages on rare paths say what happened**: when the bot's own Mark Failed on a repeat deletes the file but no new download is tracked, the Reporter is told the copy was removed and to ask the Admin for a new copy, and the Admin DM says Usher is not tracking a new download. When Mark Failed blocklisted nothing, the Admin DM no longer says a release was blocklisted and the Reporter reads "searching again". A failure after Mark Failed ran still sends the Admin its DM. A Subtitles Ticket without the subtitle service, whose Auto-fix deleted the file, gets the release wording and Mark Failed when the Reporter asks the Admin.
- **The "Is it working now?" question is not followed by an auto-close it never asked**: a flood wait or a network error other than a timeout asks again on the next run. A refused, timed-out or otherwise failed send is not sent again, and the Ticket is then not auto-closed for silence.
- **The Admin's request list says it is everyone's, and acting on another User's pending Request declines it**: the Requests Hub shows "All requests" for the Admin. A pending Request someone else made has a decline button, which declines it as the Decline button on the new-Request DM does and paints that User's Progress card as declined. The Admin's own, or one whose requester isn't known, keeps its Cancel button.
- **The Auto-fix list leaves the Admin out**: the bot's picker, its count and the admin panel's list no longer show the Admin, and "Add new Linked users to the Auto-fix list" no longer adds the Admin. An Admin id already on the list is kept when the picker is used on others.
- **A former Admin's command menu is cleared**: when the Admin Telegram ID changes, the old Admin's chat loses its /admin menu entry. An ID changed while Usher was down is not covered.
- **The Admin Hub opens only for the Admin**: a forged Hub button from a User no longer draws it.
- **Flow steps have a Cancel and a way back**: the title prompts of New request, Request for someone and Discover search, and the Admin Hub Invite prompt, have a Cancel button and mention /cancel. The Link platform and sign-in steps have the Cancel button too. Cancel ends the flow with the way back to the Hub it started from.
- **Tickets keep their way back**: a Reply resumed after signing in to Plex again, and "Request it instead" from the Tickets Hub, end with a way back. History on a comment DM with an expired Plex sign-in sends the sign-in prompt as a new message, keeps the comment and opens History after signing in. The Close, Comment timeout names Close, Comment.
- **What's new keeps its headlines**: after Send to users or Don't send, and under the final report, the Admin's message keeps the headlines, cut by whole lines to fit, and loses its Send to users and Don't send buttons.
- **Wording that was wrong in some states**: "you've used your 1 auto-fix today" when the limit is one. The Admin's pending-request DM says "waiting for approval". The Admin Hub and /help name Now playing only with the watch stats connection. Settings, Auto-fix says what Auto-fix does per Ticket type, with and without the subtitle service. /help describes Subscribe from the Admin's two notice switches. The Access ask preview says the Admin also sees the @username. Link consent and success name requests as well as tickets. /help tells a User whose Link is stored but unusable to open /account, tap Unlink, then Link.
- **One message per arrival for a show Subscribed before it arrives**: if "Now available" came first, the episode message leaves out the episodes recorded up to an hour after it, and any before it. If the episode message came first, "Now available" does not follow. Later episodes still send their own message.

## [0.31.1] - 2026-12-21

### Fixed

- **In a group, a Ticket's Fix result comes by DM, and its buttons work for their owner**: the Auto-fix, Repeat, timeout and Subtitle fix results of a Ticket filed in a group are sent to the Reporter's private chat, as the "I'll DM you" promises say. When Telegram refuses the DM, for example because the User never opened a chat with the bot or blocked it, the result is posted in the group with a line saying so and asking the User to open a chat. When the request fails to get through 3 times, with a pause between tries, the result is posted in the group with the first line only. A DM that times out may already have arrived, so it is not sent again and not posted in the group. A flood wait from Telegram is waited out and the send is repeated, for the group post too. Each wait is capped at 30 seconds, and after 3 flood waits in a row the send fails. A notice without buttons no longer pushes a live menu out of the User's history. The Ping the Admin button on a Progress card is checked against the Request or Fix the card belongs to, so its owner can tap it after 6 hours, after newer menus and after a restart. Ask the Admin and the resolve buttons on a group result keep working for the Reporter after a restart when the Ticket was filed through the bot. Other members still get "This menu isn't yours."
- **Request for someone: the Admin's messages are worded for the Admin, and the picked User is told**: the Admin's Progress card for it no longer says "They've been told" with a Ping button or "The admin has been notified". A Stuck download shows the Admin line with no Ping, a failed download just says it failed, and a declined one says "Declined" without "by the admin". The Admin gets no "New request" DM about their own Request for someone, approved or pending. A Request the User makes themselves, or someone else's, still notifies. The picked User gets one DM saying the Admin requested the title for them, plus one when its download is stuck waiting on the Admin. Each picked User whose card tracks the download gets that second DM once. A Request filed for someone is matched to its own Request by its seasons and 4K as well as the title and User, so the User's own Request for the same title in other seasons or the other 4K setting is not mistaken for it. Both DMs go only when "Request updates to requesters" is on, and a failed DM never stops the Admin's Request. The Reporter of a Ticket the Admin Fixes is still not told of a Stuck download.
- **Replying to or closing a Ticket from a DM keeps its buttons one tap away**: a Reply, Close, Close with comment or a cancelled one on the Admin's new-Ticket DM or confirmation ends with a Ticket button, and so does a Reply or its cancel on a User's New comment DM. The button brings the card back, with History included on a DM. A confirmation made from the Tickets Hub keeps its Hub back button through Fix and Close too, and a plain /issue confirmation gets the same Ticket button. A failed Reply or Close offers Try again. Unless the card was opened from /tickets, a failed Reply keeps the typed text for Try again, which leaves a reply prompt open on another Ticket working and ignores a second tap while it posts. The kept text is dropped once a later reply posts on the Ticket. Cards opened from /tickets are unchanged, except that a reply resumed after a Plex re-link now ends with a Tickets button.
- **A failed Link no longer offers Ask for access unless Seerr really refused the Plex account**: only a 401 or 403 answer from Seerr's Plex sign-in shows "Ask for access". Any other answer, or no answer, tells a User the request service isn't responding and offers Try again. The Admin gets the request system's own error text, with Try again. The Admin never gets Ask for access or "tell the admin", and those buttons refuse the Admin. For the Admin, a refused sign-in says to check the request system's connection or sign in with the Plex account that owns this server, with Try again. A typed /link whose sign-in fails with an outage, or is refused for the Admin, now gets a Try again button. /mystats and the Link error texts no longer tell the Admin to tell the admin.
- **The last failed automatic retry says no more tries will be made**: the failure that follows the last automatic retry no longer promises another try. With "Request updates to requesters" on, the Requester is told no more automatic tries will be made, and that it needs the Admin when "Failed-download alarm to the admin" is on too. With "Failed-download alarm to the admin" on, the Admin is told auto-retry gave up, with Retry. The Admin's own Request gets one message saying so, with Retry, when either of those two switches is on. A later check says the same, with the same switches, when Seerr never reported the last failure. A second report of the same failure is final too and starts no new round of tries, even when the tries setting is raised. A try is counted before Seerr is asked, so a failure that arrives at once sees the right count.
- **The Notification settings button on an old Digest works**: the button on a first Digest or Coming soon opens the Notifications menu in a private chat however old the message is, and no longer strips the message's buttons.
- **A User can close their own Ticket**: the Ticket card of a Ticket they filed, the reminder DM and the comment DM on an open Ticket have a Close button, which asks first with Yes, close it or Keep it open. It checks at the tap that the tapper's own Link filed the Ticket. A Ticket someone else filed, an unlinked User and the Admin, who has their own Close, are refused and nothing closes. An already closed Ticket says so. Keep it open, a failed check, a failed close and an already closed Ticket end with a Ticket button back to the Ticket card, and a failed check or close also with "Try again". The completion DM's Yes, close it and No, add a comment, and the Add a comment and No, leave it buttons on the timed-out and follow-up messages, no longer expire after 6 hours or 3 newer menus. In groups they still work only for their owner. The default reminder names the Ticket's title. A text the Admin customised is left as written, and the previous default saved as it was shown reads as the new default. After a mistaken No, add a comment, /cancel gives working buttons back and takes back the answered mark that tap made, so the follow-up stays open. A timeout keeps the mark. When Usher can't tell whether the card should show Close, it leaves the button out instead of failing the card.
- **Request for someone offers 4K from the picked User's Seerr permissions, and only when Seerr has a default 4K server**: the 4K button on the confirm step and on a title page reads the picked User's permissions, not the Admin's, and the Admin's own come back once the pick is gone. 4K is offered only when Seerr has a default 4K server for that media type, as well as the permission. With none, an available movie says "Already available in Plex". A failed read of the 4K setup keeps the offer as it was.
- **Unlink asks before it removes your Link**: Unlink on the Account card and a typed /unlink now, when you are linked, open a confirm that says the Link and the Subtitle languages will be removed and that getting back means signing in with Plex again. Nothing is removed until the yes tap. Back on the card, or Keep after a typed /unlink, leaves everything as it was. For the Admin the confirm also names what stops working while unlinked: Invite, Shares, /uninvite, Report a problem and the Share expiry job's removals. An Unlink button from before this change opens the confirm too while it still works, and a yes tap when already unlinked says "You weren't linked."
- **Only the Reporter's own tap marks the follow-up answered**: the Admin's "Add a note" on the completion DM after Mark Failed, "No, leave it" on the timeout DM and on the subtitle Fix DMs, and a close no longer mark the Reporter's follow-up answered, so the Reporter is still asked "Is X working now?" and the Ticket still auto-closes. The Admin's tap does its own job: it starts the comment, tidies the DM or closes the Ticket. When the Admin filed the Ticket their tap counts. "No, leave it" from someone who is neither the Reporter nor the Admin does not mark the follow-up answered, and an unlinked one gets the "DM me /link first" refusal.
- **The Admin filing a Ticket gets the Fix menu, not the Reporter's Auto-fix offer**: after the description the Ticket is filed at once, for Video, Audio and Subtitles Tickets alike, with the Ticket's own Reply, Fix and Close buttons. The Admin is offered no "Try to auto-fix?", no "Report to Admin" and no subtitle choice, and nothing is logged as an Auto-fix or noted "requested by reporter" for them. A draft resumed after a relink files without a fix too. /help gives the Admin a Tickets paragraph of their own, and the glossary's Auto-fix entry gains a sentence saying the Admin has no Auto-fix and fixes from the Fix menu. A User's offer is unchanged.
- **Auto-fix changes made in the bot take effect at once**: a tick or untick on the Auto-fix list or Allow all users in Settings, Auto-fix, the Auto-fix button on a Share card, and "Add new Linked users to the Auto-fix list" at Link time now apply as soon as they are saved, as a save in the admin panel does. Before, the offer, the check before a fix runs and /help followed the old list until a restart or a panel save.
- **A Request card no longer says "Looking for another release" after its stuck download is imported**: when a card that showed the Stuck line sees its download leave the queue, it reads the app's history first. An import since the card started grabbing, of the movie or in the requested seasons, changes the line. It reads "Downloaded, waiting for Plex to add it" when the movie or every requested episode has a file, and otherwise "Part of it is imported. This card updates when the rest arrives." When Usher knows which download was stuck, only an import of that download counts. Either line stays until the title arrives or the card's 24-hour timeout. No import found still says "Looking for another release", and an unreadable history leaves the card as it was.

### For users

- You can now close your own Ticket from its card.
- If you report a problem in a group, the result now comes to your private chat when it can.

## [0.31.0] - 2026-12-20

### Added

- **`/discover` opens the Discover Hub**: Search, Trending, Coming this week and My subscriptions, which is left out when the Admin has both Subscription DMs and new-episode pings off, or for a User without a Link, as the Notifications menu leaves out Subscriptions. The command menu lists /discover right after /request, for Users and for the Admin, and /discover followed by a title searches at once. Search runs the same search and results as New request, with a prompt that fits Discover and the results line "Pick a title to open its page", ends back at Discover, and its Try again and timeout notice start a Discover search. A Request filed from a Discover search ends with a button back to Discover, and a cancelled Discover search, also one started by /discover with a title, points at /discover to start over, not /request. A User without a Link who opens Search or Trending is told to link first. The Subscriptions page opened from My subscriptions goes back to Discover, one opened from Account, Notifications goes back to Notifications, also after an Unsubscribe or an Automatic subscriptions tap, and a typed /subscriptions goes back to Notifications. A page that came from Notifications has a button that opens Discover, also with an empty list, and its empty text no longer points at the picture button. The glossary gains Discover, decision record 0009 names /discover as a Hub, after /request, and /help, the bot's welcome text and the menu descriptions say where to Subscribe.

- **A show's Request result offers Subscribe for new episodes**: the result message of a Request for a show, approved or waiting for approval, has a Subscribe button and the line "Subscribe to hear about new episodes.", above the button back to the Hub. The same goes for Request remaining seasons and for a Request resumed after a relink. Request remaining seasons still resumes nothing after a relink. A requester already subscribed to the show, a movie's result, a Request for someone and a failed subscription lookup get no offer. Tapping it subscribes and swaps the button to Unsubscribe, and every other button stays. Filing a Request alone writes no Subscription.

### Changed

- **Trending and Coming this week moved from the Requests Hub to Discover**: the Requests Hub holds New request, My requests and, for the Admin, Request for someone, and its text no longer mentions Trending or this week. Trending, Coming this week and every list reached from Trending go back to Discover. In Trending, its categories, genres and More like this, a number opens the title's page and the picture row is gone. Buttons already in a chat keep working: an old Requests Hub Trending or Coming this week button opens its list, which goes back to Discover, an old list's number and picture buttons and its Requests Hub back button, an old confirm button, and typed /trending.
- **A number in Coming this week opens the title's page**: each entry on the page is numbered, counting on across pages, and its number opens that title's page as a new message under the list, which stays. A title listed twice on a page has one button, an entry with no movie-database id is listed without one, and a failed lookup says the title couldn't be loaded. Prev, Next, Only my subscriptions and the back button work as before.
- **The detail card is now the title page, with the button that fits the title**: wherever a detail card opened, from the picture buttons in `/request` and Trending, which later became numbers, and the Digest and Coming soon details buttons, the page now shows the button or buttons that fit the title's state. A title nobody has asked for, with no status or one of unknown or deleted, offers Request, which opens the season picker for a show or the confirm step for a movie as a new message under the page, and no longer offers Subscribe. On a page opened from /request search results a movie's Request files at once. A title on its way, pending or processing, offers Subscribe, and a movie on its way also offers Request in 4K to a viewer allowed 4K while the 4K copy is not pending, processing or available. A movie on its way that the viewer Requested themselves, other than in 4K only, says they will get a DM when it is available and offers no Subscribe, unless the lookup of their Requests fails or the Admin has Request updates to requesters off. A show that is here, wholly or partly, offers Subscribe, plus Request remaining seasons when a season is left, now also to a viewer without a Link. A movie that is here offers Watch now when Seerr has its link, and Request in 4K to a viewer allowed 4K while the 4K copy is not pending, processing or available. A blocklisted title offers neither Request nor Subscribe. Unsubscribe shows whenever the viewer is subscribed, whatever the state. More like this, Dismiss and, for a User with a Link, Plex watchlist stay. The Request button on a page opened outside /request search results re-reads the title first, so a title requested since the page was sent gets the same answer as a Trending number tap. A User without a Link who taps Request, Request remaining seasons or Subscribe is told to link first. A number in a Trending list opens the page too, see Discover. The glossary gains Title page, and decision record 0011 says why there is one title page with two ways in.
- **A number in `/request` search results opens the title page**: the page is a new message under the list, which stays and keeps working, and the picture row is gone. An already requested title opens its page with Subscribe, except on a movie you requested yourself, in place of the "It's on its way" alert. Request on a movie's page sends the Request from the page, with no confirm step: the page shows the remaining-limit line, and Request in 4K beside Request for a User allowed 4K while the 4K copy is not pending, processing or available. A movie that is here or on its way offers Request in 4K by the same rule. Request on a show's page opens the season picker under the page, then the confirm step, as before. The Request is filed once however often it is tapped, a Request button from an older search sends nothing and says so: that the menu is from an older search while a /request is open, or that it is out of date once no /request is open, and the result keeps its wording, the button back to the Requests Hub and the Progress card. When Plex rejects the sign-in, the Request is saved and the sign-in prompt sends it afterwards, as from the confirm step. During Request for someone the page names the person, offers only its Request buttons and Dismiss, and files as that person. If the pick was lost meanwhile, nothing is filed. A Trending number, a Request on a title page opened elsewhere, or Request remaining seasons or its Send, tapped while a Request for someone is open, is refused with "Finish or /cancel the open request first." and the person stays picked, where it used to drop the person and file as the Admin. Picture and confirm buttons already in a chat keep working while their search is current. The list's other numbers and its page arrows keep working at a show's season picker and confirm step too: a number opens that title's page and drops the half-made season pick.

### For users

- New /discover: search titles, see what's trending and what's coming this week.
- Tap a title's number in search, Trending or Coming this week to open its page.
- After you request a show, tap Subscribe to hear about new episodes.

## [0.30.0] - 2026-12-20

### Added

- **Trusted Proxies on the panel's Password page**: the reverse proxies whose `X-Forwarded-For` and `X-Forwarded-Proto` Usher believes can now be set in the panel, as IPs or CIDRs separated by commas. A save applies at once, with no restart. Invalid entries are refused with a message naming them, and the typed text stays in the box. Blank means forwarded headers are ignored. The `TRUSTED_PROXIES` variable now only seeds the setting once, on a fresh install or into settings saved by an older version, so an upgrade changes nothing. After that the panel's value wins, and a blank saved in the panel stays blank. Invalid entries, in the variable or in a hand-edited or restored settings file, are logged at start and left out.

### Fixed

- **Bazarr Test no longer fails on a slow user store read**: the read of the languages Users chose, used for the Test's warnings, ran before the warnings' time limit started, so a slow read could fail the whole Test. It now counts against the warnings alone: the Test passes with a note that not all of Bazarr's details were read in time.
- **Subtitle fetch forgets titles nobody tracks any more**: its record of searches, "gave up on this file" included, was never pruned. After a pass that read every title tracked for Users who have a Subtitle language, whether their own pick or the Admin's default, and listed each one's files, in full, the records of files no tracked title has any more are deleted. A pass prunes nothing when it could not read a User's titles, could not list a title's files, failed on a title, ended early, or saw the connections change. A cut-off or unreadable Request list counts as titles it could not read, and so does having no Seerr connection for a User who has a Seerr account. So a row of a file that a tracked title still has is never deleted.
- **Subtitle fetch backs off when Bazarr refuses a search**: a search answered with a 4xx other than 401, 403, 408 or 429 was never recorded, so a title Bazarr always refused was searched again in full every 6 hours. It is now recorded like any other attempt: it waits 1, 3 and 7 days and counts toward "Searches per pass". A rejected key still ends the pass.
- **Specials Tickets use the Specials play for the transcode tip**: a Ticket on a Specials episode, which is season 0 with an episode number, read the newest play of that episode number in any season. Only a play of season 0 counts now. Season 0 with no episode still means the whole show.
- **Subtitle fix checks the season of the episode it matches**: the episode was matched on its number alone. It now also needs the Ticket's season, as the Sonarr Fixes do.
- **Quick comments on a Ticket notify the right person**: when two people commented on a Ticket close together, the "New comment" notice could go to the person who wrote the comment and not to the other one. Usher now finds the writer by matching the comment's text against the Ticket's comments, not by taking the newest commenter. When the writer can't be told, because different people wrote the same text or nothing matches, the Reporter and the Admin are both notified, once each. The username match still applies when the Ticket can't be fetched or Seerr omits the user ids. The Reminder job still goes by the newest commenter.
- **Auto-fix follow-up messages go to the Reporter's private chat**: for a Ticket filed with /issue in a group, the "Is it working now?" question and the "I closed ticket" notice were posted in the group, where everyone saw a message meant for one person. Both now go to the Reporter's private chat, also for Tickets already waiting. A failed send is logged and not retried, and never falls back to the group. The question's buttons work from the private chat. A Ticket filed in a private chat behaves as before. The completion and timeout messages still go to the chat where the Fix was started.
- **Subtitle card and subtitle fix wording**: the Subtitles card promised searches whatever the Admin's fetch switch said, and with no languages loaded it said "only your current picks are shown" above no buttons. It now promises nothing while fetching is off and says to try again when no picks exist. A removed subtitle is no longer called "replaced" before a new one exists, and a file that changed mid-fix reads "I stopped waiting" in place of "was stopped". The Admin's Search on a built-in-only language no longer points to Replace or Sync, the Admin no longer reads "ask the Admin" or "Your report stays open for the Admin", and the Admin's Redownload Repeat for a missing subtitle language no longer offers Mark Failed. README says a file change during a sync keeps the use.
- **Test all says when nothing was tested, and the Auto-fix page text is current**: with every connection skipped as not set up, Test all showed PASS. It now shows a neutral "Nothing tested". The Auto-fix page text now says an Audio Ticket also blocklists the release, that a Subtitles Ticket for one episode or a movie gets a subtitle fix when Bazarr is set up, and that a Repeat for an Audio file lacking the original language triggers the switch while a missing Subtitles language never does. Three labels now match: "No subtitles" has its magnifying glass on every offer, the Admin's language picker goes back with the "Ticket" button, and the timeout message of a subtitle fix has "No, leave it" like the other timeout messages. README's Audio example shows "Movie:" as the bot prints it.

## [0.29.0] - 2026-12-19

### Added

- **What's new DM for the Admin after an update**: when Usher starts on a newer version than the one the Admin was last told about, the Admin gets one "What's new" DM after the "Bot is online" DM. It lists the bold headline of every Added, Changed and Fixed entry in CHANGELOG.md for each release since, newest first, and names the version the Admin came from when it covers more than one release. A long list drops the oldest releases and ends with a line saying older notes were left out. The Admin hears about each version once: a restart on the same version sends nothing, a new install sends nothing, a downgrade sends nothing, and an upgrade from a version before this feature covers the current release only. When a DM is due, the Admin's version is remembered only after it went out, so a blocked Admin or a Telegram error means the next start tries again. A missing or unreadable CHANGELOG.md, or no section for the running version, logs a warning and sends nothing. The Docker image now carries CHANGELOG.md.
- **The Admin sends Users the What's new notes, or skips them**: a release in CHANGELOG.md may hold a `### For users` subsection of plain-word bullets. The What's new DM then adds "Users will get:" with the exact text Users would receive for every release since Users were last sent or skipped, and two buttons, Send to users and Don't send. With no User notes the DM says "Nothing for users this time." and has no buttons. Send to users runs the Broadcast job under a "🆕 What's new" header, as HTML, to every Linked user except the Admin, at the same pace, resuming after a restart like a Broadcast, and the DM becomes the sent and failed report. Don't send makes sure Users never get those notes, even after a later update. An update the Admin does not answer folds into the next DM. The job and the "sent up to" version are saved in one step, so two quick taps send once, and a tap on an old or answered DM changes nothing and says so. The Users text is kept short enough that the DM stays one message, and a typed Broadcast is unchanged.
- **What's new button on /help**: /help now ends with a What's new button when CHANGELOG.md holds For users notes for the running version or an older one. A tap sends a new message with the notes of the newest such release under its version, so a User who joined later or missed the update message can read them. The button works for Linked and unlinked Users and the Admin, in a DM and in a group. In a group, as with other menus, only the person /help was sent to can tap it. /start has no button. A missing or unreadable CHANGELOG.md leaves the button off, and a tap after the notes went missing answers with a short line and sends nothing. Unreleased notes are never shown.
- **Reminder text for the Reporter**: the panel's Tickets page has a box for the reminder a Reporter gets, up to 1000 characters. `{title}` in it becomes the Ticket's title, and an empty box means the default text.

### Changed

- **Ticket reminders go to whoever owes the next reply**: on a Ticket with no Auto-fix, the reminders at the Follow-up delay and the Auto-close age went to the Admin whoever had spoken last. When the Admin commented last, the Reporter is now reminded instead, with a comment on the Ticket made as the Admin and, when the Reporter is linked, a DM with Reply and History buttons. When the Reporter or anyone else commented last, when no one has replied since the report, or when Usher cannot tell who commented last, the Admin still gets the DM as before. The Admin's own Tickets still get no reminder, and Tickets with an Auto-fix work as before.

### For users

- After an update you may get a short What's new message like this one.
- /help now has a What's new button with the notes from the latest update that had any.

## [0.28.0] - 2026-12-18

### Added

- **The Reporter is asked after an Admin Fix**: when the Admin's Redownload or Mark failed on someone else's Ticket completes, Usher comments on the Ticket as the Admin, names what was replaced and asks the Reporter whether it is working now. A whole-season or whole-show Fix gives the number of episodes replaced. There is no comment on the Admin's own Ticket, on a Ticket already resolved, after a timeout or a failure, or when Usher cannot tell whose Ticket it is. If Seerr refuses the comment, the Admin's completion message still goes out.

### Changed

- **Plex scan after a whole-season or whole-show Fix**: with the Plex server connected, Usher now asks Plex for one scan once Sonarr has every file, and the Fix completes only once Plex lists every new file, as a one-episode Fix already did. A season scans its own folder and a show scans the show's folder. When no folder can be read, the whole Library is scanned.
- **Admin wording on someone else's Ticket**: after a Fix on a Ticket the Admin did not file, the completion message asks the Admin to close it or add a note for the Reporter, by name when Seerr gives one. The note prompt asks what the Reporter should see, and the confirmations no longer thank the Admin or say the problem is still broken. The same goes for the Admin's subtitle fixes. The wording on the Admin's own Ticket, and for every other Reporter, is unchanged.

### Fixed

- **Progress percent on a Fix over several episodes**: the percent covered only the downloads still in the queue, so a season could sit at 55% and then jump to 98%. It now covers every episode in the Fix and shows a count such as "14 of 24 episodes". It does not drop while Usher runs, and it stays under 100% until every file is back.

## [0.27.1] - 2026-12-13

### Changed

- **/help is a guide to the bot**: /help gives one paragraph each for Requests, Tickets and Account, naming Subscribe, the Digest, Coming soon, Auto-fix, Ask the Admin, Notifications and Subtitles, and leaving out whatever this server has off, not connected, or that the User cannot use. The Digest and Coming soon show only while on with a frequency offered, Subtitles only with the subtitle connection, My stats only with the watch stats connection, Automatic subscriptions only with the watch stats connection and Subscriptions on, and Auto-fix only for a User who may use it. Ask the Admin shows only to a User who may use Auto-fix, not to the Admin. A User who is not Linked is told to link in /account first. The Admin also gets a paragraph on the Admin Hub and the Admin-only parts of the other Hubs, with the connection status in a DM and a /status pointer in a group. The Admin Hub paragraph names Invite, Shares, Status with Now playing, Broadcast, Digests, Settings, and Downloads when it is set. /start keeps its greeting and shows the same guide. The old typed-command lines are gone from the text, and every typed command still works. The command menu descriptions for /request, /account, /help and /admin now match the Hubs, and the Admin Hub's text names every button it shows, from the same sentence /help uses for the Admin paragraph. If the Link store cannot be read, /help and /start skip the link first line instead of failing.

## [0.27.0] - 2026-12-13

### Added

- **Auto-fix list by name on the panel**: the panel's Auto-fix page lists Linked users by name, each with a tick that puts them on or off the Auto-fix list, in place of the box of Telegram IDs. A Linked user with no display name shows as `User` and their Seerr number. Only Linked users can be added. An ID on the list whose person is no longer a Linked user is shown as no longer Linked and stays until the Admin unticks it. With no Linked users the page says so and still saves. Unticking Allow all users keeps the list as it was.
- **Remove no longer Linked in the bot**: the bot's Settings, Auto-fix picker has a button such as Remove 2 no longer Linked, shown only when the list holds IDs whose person is no longer a Linked user, that takes all of them off at once and keeps every Linked user.
- **Auto-fix from a Share card**: in the bot, a person's Share card shows whether they can Auto-fix and a button to switch them on or off the list, when the Share's Plex username is on a Link. A Share with no Link says the person has not linked yet and shows no button. With Allow all users on, the card says everyone can Auto-fix and the button still edits the list.
- **Add new Linked users to the Auto-fix list**: a new switch on the Auto-fix page in the panel and the bot, off by default. With it on, a person who completes a new Link is put on the Auto-fix list, and the Admin can still take any one person off later. It adds nobody who linked before it was turned on, a person who unlinks and links again is added again, and signing in again on a Link that already exists adds no one.

### Fixed

- **Odd Auto-fix IDs in settings**: a hand-edited Auto-fix list value such as `²` or `--5` in the settings file or the environment is now left out instead of stopping Usher from loading its settings.

## [0.26.0] - 2026-12-13

### Added

- **Settings in /admin**: the Admin Hub has a Settings button that opens a menu of Connections and the panel's "What Usher does" pages, named and ordered as the panel has them: Messages to Users, Alarms, Failed requests, Auto-fix and Tickets. An Open admin panel link for keys, addresses and connection setup shows only when the Usher admin page address is set. Messages to Users has the panel's six notification switches: Request updates to requesters, new-request notices to the admin, the failed-download alarm to the admin, Ticket DMs, Subscription DMs and New-episode pings, which the panel calls Follow pings. Alarms has the four alarm switches and steppers for the low disk percent and GB limits. Failed requests has the retry switch and the number of tries, 1 to 5. Auto-fix has Allow all users, the Auto-fix list, picked from Linked users by name 10 to a page, the per-user daily limit, Unlimited, and blocklisting on a repeat. Tickets has the follow-up switch and the Follow-up delay and Auto-close age in days, and refuses an Auto-close age that is not greater than the delay, saying why. Connections holds the options that are not keys or addresses: subtitle fetch and its searches per pass, the inactive Share days and the download queue boost, set to Off, High priority or Force, each shown only while its connection has an address and a key, and with none set up the page says so. The Digest and Coming soon fields stay on the Digests card. Every tap saves at once to the same settings as the panel and redraws the card showing the new value, so a change in the bot shows on the panel and the other way round, and a save that fails is undone and says so. A field the panel flags as restarting Usher shows the same note on its card. Each page has a button back to Settings and the menu has one back to the Admin Hub. Admin only, in a DM only.

### Changed

- **Panel number checks**: the panel's Auto-fix daily limit, Tickets days and Tautulli inactive Share days use the same rule and wording as the bot's Settings cards, such as "Per-user daily limit must be a whole number of 1 or more."

## [0.25.0] - 2026-12-13

### Added

- **Digests card in /admin**: the Admin Hub has a Digests button that opens one card with the Digest and Coming soon switches and the Daily, Weekly and Monthly slots. Each slot has its own on/off and Earlier and Later hour buttons that wrap from 23 to 0, Weekly has a day button that steps through the week, and Monthly has a button that cycles the 1st, the 15th and the last day. Every tap saves at once to the same settings as the panel's Messages to Users page and redraws the card, so a change in the bot shows on the panel and the other way round. When times are shown in UTC, including when no time zone is set, the card says so. Admin only, in a DM only.
- **Fix a whole season or a whole show**: on a Ticket for a whole season, or for all seasons as made in Seerr's own UI, the Admin's Fix menu now offers Redownload and Mark failed, with a line counting its episode files, such as "Season 2: 10 episode files". Tapping either first asks to confirm and names what it will do, such as "This will delete and re-search 10 episode files across 1 season." Cancel changes nothing. It deletes and searches again only the episodes that have a file, so episodes that never downloaded are not searched, and a whole show covers every season from 1 up and leaves Specials out. With no file in scope it says so and does nothing. Mark failed blocklists each release once, so a season pack is blocklisted once, and deletes a file shared by several episodes once. One Progress card follows the whole run and does not wait for Plex. If some files fail the run carries on with the rest and the card says which episodes failed. A Reporter's Auto-fix on a whole season, the subtitle actions and Auto-fix blocklists on a repeat still refuse a whole season.

### Changed

- **Bazarr Test on a big library**: the Bazarr Test counts the shows and movies with no language profile faster on a library with thousands of titles. Bazarr 1.6.1 or later is asked in two small requests for each instead of the whole lists. The two are read together, after one read of Bazarr's version, and a list is read in full if Bazarr sends no total. An older Bazarr, or one whose version cannot be read, is read in full as before. Each read now has its own 5 seconds, so one that runs over adds its own note, such as "Could not read Bazarr's movies list in time.", and the other results still show. "Could not read all of Bazarr's details in time." can still appear as a last backstop if the whole check runs long. The Bazarr page's pass over titles with no profile asks Bazarr for only those titles.

- **Coming soon message**: users get a Coming soon message on the Digest's Daily, Weekly and Monthly slots, listing the titles Requested on this server that the server has no record of, or holds as unknown, pending or processing, since the last one, each with a details button and Subscribe. Available, partly available, deleted and blocklisted titles are left out. It has its own page under Account, Notifications, with its own Daily, Weekly and Monthly ticks, with everyone starting on Weekly, and the same 5, 10 or 20 titles setting as the Digest. It leaves out titles the user Requested or Subscribes to, ranks by popularity with "and N more", and never says who Requested a title. The first one opens with an intro and a Notification settings button. With the Coming soon switch off on the panel nothing sends and its button is hidden. Nothing sends for an empty period, and a restart inside the send hour never sends it twice.

- **Digest on the Admin's schedule, to the frequencies each user ticks**: the Digest page under Account, Notifications, Digest now has a tick for Daily, Weekly and Monthly, each showing its schedule, such as "Weekly: Sundays at 6:00 PM CST" in the server's time zone. Only the frequencies the Admin has on are shown, and every User starts with Weekly ticked, replacing the old Daily on/off switch. Each slot sends at its own hour and day to the Linked users who ticked it. It covers everything since that slot's previous send, or on its first send 1 day, 7 days or one month, and an empty period sends nothing. A restart inside a send hour never sends a slot twice. With the Digest switch off nothing sends and the Digest button is hidden, and so it is when the Admin has all three slots off. The Daily Digest now covers the time since the last one, not the previous calendar day.

- **Digest lists new titles only, most popular first**: a Digest now lists new movies and new shows only. A movie counts when its first import falls in the period. A show counts only when its first import falls in the period and every episode file the server holds for it was added with that first import, give or take a few minutes, or later, so new episodes or a new season of a show already there never count. Titles you Subscribe to or Requested yourself are left out, and so is a title you were already told about on arrival. Titles are ordered by the movie database's popularity number, highest first, ties by title, and the Digest page offers 5, 10 or 20 titles per message, 10 by default, with the rest counted as "and N more". Each title has Watch now, or a details button when there is no link, and each show has a Subscribe button.

## [0.24.0] - 2026-12-05

### Added

- **Time zone from the panel**: the Messages to Users page has a Time zone dropdown of named zones, such as America/Chicago. Until you pick one it shows the container's own zone, from its TZ setting, and says so. The Digest hour and day, the episode days in Coming this week, the "tested" times on the panel, the Played date on a Ticket, the dates on older Requests and Tickets, Share Expiry dates, the backup download name and the pre-restore folder name all use the chosen zone, and a change applies at once with no restart. Log times, Tautulli query dates and movie release days in Coming this week stay as written. A Digest never repeats hours an earlier one covered, and changing the Digest hour skips none. A saved zone that is empty or unknown falls back to the container's.
- **Subtitle languages from the panel**: the Bazarr page has a Subtitle languages section that lists the languages Bazarr has enabled and adds more from a list of the others. A language a User chose shows as in use and cannot be disabled, and any other can. When Usher cannot check which languages Users chose, Disable is not offered and a disable is refused. Two changes made at once from two tabs both apply, and a change is refused rather than switching off an enabled language Usher cannot list. A language you add shows on every User's Subtitles card on their next tap, with no restart. Usher sends Bazarr only its list of enabled languages and leaves its other settings and language profiles alone. With Bazarr not connected or not answering, the section says so and the rest of the page still saves.
- **Subtitle languages on titles**: a Request or Subscribe now adds the User's subtitle languages, and the Admin's Always get languages, to the title's Bazarr language profile. Usher may add language profiles named "Usher: ..." in Bazarr: it reuses a profile with the title's current languages plus the new ones and the same cutoff, original-format and must-contain filters, or creates one such as "Usher: English + Spanish", and writes Bazarr's whole profile table back to do it, so a change made in Bazarr's own screen in the same second can be lost. It only adds, never removes a language, and sends Bazarr's other profiles back unchanged. A Request made for someone else adds that person's languages and Always get. A title Bazarr does not list yet, or a language Bazarr has not enabled yet, is retried by the 6-hourly subtitle job until it works, then done once, and dropped after 14 days. Titles waiting take turns, and a title already tried keeps its place when a language is added to it. At most 1000 saved languages wait at a time, not counting the title just added to. Past that, the oldest titles are dropped with all their languages. That job now runs whenever Bazarr is connected, with or without the fetch switch, and also works through the titles with no profile, up to 200 of each kind a pass, giving them the Always get languages, or nothing when Always get is empty. The Bazarr page has Always get and Default for users, and neither can be disabled as a language while it is set. A User who has not tapped a language or None on their Subtitles card has the default everywhere, including the subtitle fetch and the subtitle fixes, and the card has a None button to keep none. If you cleared all your subtitle languages before this update, tap None on your Subtitles card to keep none. Changing a User's languages later does not change titles they already Requested or Subscribed to.
- **Image labels**: the Docker image now carries its name, description, source and license, and an Unraid icon label pointing at the same flashlight icon as the Unraid template.

### Changed

- **Digest schedule settings on the panel**: the Messages to Users page now holds a Digest switch, a Coming soon switch and three schedule slots shared by both: Daily at an hour, Weekly on a day at an hour, and Monthly on the 1st, the 15th or the last day at an hour, each with its own switch. Hours run from 0 to 23 and a value outside that is refused. A new server starts with all of them on, Daily at 6:00 PM, Weekly on Sunday at 6:00 PM and Monthly on the 1st at 6:00 PM. An existing install gets the Digest turned on once by this update, and its old Digest hour carries into all three slots. The Digest DMs switch is gone, since the Digest switch covers it, and a backup that holds the old fields still restores. The row for Messages to Users on the panel's overview now counts the new switches.
- **Notifications menu in /account**: the Account Hub's Notices button is now Notifications and opens a menu of Subscriptions and Digest. Subscriptions shows one list of everything you are subscribed to, a show once, with a remove button for each, the Automatic subscriptions switch, which shows only when Tautulli is linked, and a back button. The Digest page keeps the on/off switch the Notices card had. The menu hides anything the server has off, and says there is nothing to set right now when everything is off. The Requests Hub no longer has a Subscriptions button, and an old one in a chat still opens the new list. `/subscriptions` and `/follows` typed open the same list.
- **Usher runs as a non-root user in Docker**: the container starts as root only to give `/data` to `PUID:PGID`, then runs Usher as that user. The defaults are `99:100`, which are Unraid's nobody and users. The first start after an upgrade changes the owner of existing files in `/data` that another user owns, without changing their permissions. Usher warns about the first five files it cannot change, counts the rest, and starts anyway. Starting with `--user`, or setting `PUID=0`, skips the drop. Paths set by `STORE_PATH`, `ENCRYPTION_KEY_PATH` and `PLEX_CLIENT_ID_PATH` outside `/data` are not changed. The Unraid template and the compose file have PUID and PGID settings.
- **Warnings before Restore and a backup without a passphrase**: the Backup page now shows a pop-up before Restore and before a download with the passphrase left empty. Restore asks: "Restore overwrites your current settings and data. Continue?" The download asks: "This backup has no passphrase, so it holds every key and token in plain text. Download anyway?" OK goes ahead and Cancel leaves the page as it was. A backup with a passphrase downloads with no pop-up, and the plain text warning on that form shows only while the passphrase is empty. Without scripts the page shows a box to tick instead, and Usher refuses the upload or the download without it, even from a browser that skips the tick. Neither asks for the password again.
- **Large disks show their sizes in TB**: the status screen's Free space list and the low disk space alarm now show a size of 1 TB or more in TB, for example "104.3 TB of 214.6 TB", and keep GB below that. Each size picks its own unit. Sizes use binary units, where 1 TB is 1024 GB, the same as the Low disk GB setting, which stays in GB.

### Fixed

- **Stuck downloads that stay on "downloading"**: a finished download that needs manual help is now caught even when Sonarr or Radarr leaves it in the downloading state with a warning. It becomes a Stuck download after 15 minutes like the others, so the Admin gets the DM and the Progress card shows its line. A warning on a download that is still in progress is not flagged.

## [0.23.1] - 2026-12-04

### Changed

- **One word, Subscribe**: every Follow and Unfollow button and message is now Subscribe and Unsubscribe, and Automatic follows is now Automatic subscriptions. Subscribe on a movie tells you once when it arrives. Subscribe on a show tells you when it arrives, if it is not on the server yet, and about each new episode after. Unsubscribe removes all of it. The Requests Hub's Subscriptions button lists movies and shows together, a show once, and the separate Follows button is gone. Shows you followed before show as Subscribed, with nothing to migrate. The welcome text now says "Subscribe to it from request to Watch now".

- **Telegram bot on the Settings overview**: the Telegram bot is now the first row of the Connections list and shows its last Test result like the other connections. Its Test checks the saved bot token with Telegram. The Test button, a save, Test all and the daily check all run it, and the token never shows in a result. A save that restarts Usher tests the new token first and still restarts when Telegram does not answer in time.
- **Status column on the overview**: each row's status sits in a right-aligned column by the chevron, with the dot beside its word and the time of the last Test under it. Phones still hide the time. Test all results show the same dot before PASS, FAIL or Skipped.

### Fixed

- **Web admin panel behind a reverse proxy's path prefix**: every link, form, redirect and Test button in the panel is now relative to the page, so the panel works when a proxy serves it under a path such as `https://example.com/usher/` and strips that path, as well as on its own subdomain or by direct address. No new setting is needed. Set the Usher Admin UI URL to the address with the path so the startup DM and the Seerr webhook URL include it.

## [0.23.0] - 2026-12-03

### Added

- **Bazarr connection**: a Bazarr page in the web admin panel takes the URL and API key, a "Fetch subtitles for tracked titles" switch and a cap on searches per pass. Test Bazarr checks the connection and passes with warnings for what is missing, such as language profiles or providers. It fails only when Bazarr cannot be reached or rejects the key.
- **Subtitle languages**: Linked users pick the languages they want subtitles in on a new Subtitles card in the Account Hub, shown when Bazarr is set up. Unlink deletes them.
- **Subtitle fetch**: with the switch on, Usher asks Bazarr every 6 hours for the missing subtitle languages of every movie and show a User Requested, Follows or is Subscribed to. It skips a language the file already has or the title's Bazarr language profile covers, and retries a missing one after 1, 3 and 7 days.
- **Subtitle fixes on Tickets**: with Bazarr connected, a Subtitles Ticket on one episode or a movie offers No subtitles, Wrong subtitles and Out of sync instead of deleting the video. Usher searches for, replaces or re-times the subtitle through Bazarr, watches for the result, and tells the Reporter. These follow the Auto-fix allowlist and daily limit, and the day's use is given back when nothing comes of a search or replace.
- **Subtitle actions in the Admin's Fix menu**: Search subtitles, Replace subtitles and Sync subtitles sit beside Redownload and Mark failed on a Subtitles Ticket, with no daily limit.
- **File languages on Tickets**: the Admin's Ticket card and new-Ticket DM show the file's audio and subtitle languages, such as "Audio: eng, jpn. Subtitles: eng (separate), spa (built in)".
- **Transcode tip**: when the Reporter's last play of the title was transcoded, the Auto-fix offer and the Subtitle fix choice start with which parts were converted and a step to try first: set the app's video quality to Original or Maximum. Needs Tautulli.
- **Test all** on the panel's Settings overview runs the Test of every set-up connection at once and updates each row with its result.

### Changed

- **Audio Ticket Auto-fix** is now a Mark failed: it blocklists the release on disk when Radarr or Sonarr can identify it, so the same wrong-language release is not grabbed again. The offer and confirmation say so.
- **Repeat** now also covers language: an Audio Ticket's new file that still lacks the title's original language, or a Subtitles Ticket's new file with none of the Reporter's subtitle languages, counts as a Repeat. The day's use is given back and Ask the Admin is offered. A missing subtitle never triggers blocklist-on-repeat.
- **Ask the Admin** on a subtitle Ticket talks about the subtitles, and its DM has no Mark Failed button.

## [0.22.0] - 2026-12-01

### Added

- **Stuck downloads**: when Radarr or Sonarr says a download from a Fix, or from a Request made in Usher, needs manual help for 15 minutes, the Admin gets one DM about it with a link to the app's page, and another when it clears. The 5-minute alarm check does this, with its own switch on the panel's Alarms page, and /status lists the Stuck downloads. The Progress card of the Fix or Request says the download is stuck and shows a Ping the Admin button, which sends the Admin a short reminder at most once a day per person per download. The card goes back to normal once the download clears.
- **Remove, block and search again** on the Stuck download DM: one tap removes every queue record of that download from the download client, blocklists it and searches again, and the DM is edited with the outcome.
- **Import** on the Stuck download DM, when Usher can tell what the files are: the button names the match, such as "Import as S02E05", "Import 8 episodes" or "Import the movie". A tap checks the match again first and imports only when it has not changed.
- **Connection status in the web admin panel**: each connection remembers its last Test: passed or failed, the detail line, when, and whether the Admin or the daily check ran it. The overview shows OK, Failed, Not tested yet, Not tested since the change or Not set up for each one, and a banner when a connection is failing now. Saving a connection runs its Test. Usher also tests every set-up connection once a day, starting shortly after startup, and sends no message about it. A Test stops after 20 seconds and then says the service did not answer.
- **Restart warning**: the Telegram bot page warns, and relabels Save as "Save and restart", while the bot token or the Admin's Telegram user ID differs from the saved value.

### Changed

- **Web admin panel layout**: `/admin` opens on a Settings overview of three lists: Connections, What Usher does and Account. Each list has one row per topic with its status or a summary. Each topic has its own page and its own Save: Seerr, Plex, Radarr, Sonarr, Tautulli, SABnzbd, Telegram bot, Messages to Users, Alarms, Failed requests, Auto-fix, Tickets, Password, and Backup and restore. The webhook secret and its Test are on the Seerr page now. Radarr and Sonarr are separate connections, each with its own Test. A save that fails keeps what was typed, except secrets. Old `?tab=` links open the page that now holds that form.
- **First-time setup** is a 3-step wizard for the panel account, the Telegram bot and Seerr, with a progress bar and a Test for Seerr. Without JavaScript all three steps show on one page.
- **Panel look**: new dark and light themes taken from the logo, and the logo in every page header and as the favicon. A saved light theme stays light.

## [0.21.0] - 2026-11-28

### Added

- **Plex server connection in the web admin panel**: a new Plex tab takes the Plex server's address and token, with a Test button that shows the server's name and its Libraries, or says the server could not be reached or the token was rejected. With the fields empty Usher behaves as before.
- **Fixes wait for Plex**: with the Plex server connected, an Auto-fix, Redownload or Mark Failed completes only once Plex lists the new file with the same name and size. Once the download lands, Usher asks Plex to scan for it and shows "Downloaded, waiting for Plex to add it" until then. A Fix that times out at this step says the file downloaded but Plex has not added it yet.
- **Ticket follow-ups**: for a Ticket with no Auto-fix, the Admin gets a reminder once at the Follow-up delay and once at the Auto-close age, 3 and 7 days by default. Usher never closes those Tickets. After an Auto-fix, the Reporter is asked once whether the title is working now: Yes closes the Ticket, Still broken tells the Admin and offers to add a comment. With no answer by the Auto-close age, Usher closes the Ticket with a note and tells the Reporter once. A Ticket reopened on the web is followed up again. The web admin panel's Ticket follow-ups section turns this on or off and sets both ages.

### Changed

- **Auto-fix offer for the Admin**: when the Admin files an episode or movie Ticket of the Video, Audio or Subtitles type, Usher now offers Auto-fix right away, with no daily-limit line.

## [0.20.4] - 2026-11-16

### Changed
- **Users no longer see backend service names**: messages, buttons and error replies a User can see now say "the request system", "the download system", "the downloader" or "watch history" instead of Seerr, Sonarr, Radarr, SABnzbd or Tautulli. Plex keeps its name. Fix previews read `Movie: Title (Year)` and `Episode: S01E03 "Title"` instead of `Radarr:` and `Sonarr:`, for the Admin too. The request DM's "Open in Seerr" button now reads "Open on the web". The Admin's own screens (connection status, health alarms, Downloads, Invite and Shares, Now playing, the Fix menu's not-configured lines, request approval DMs) and the web admin panel keep the service names.

## [0.20.3] - 2026-11-16

### Changed
- **Remove now asks first**: the Remove now button on the Share expiry reminder used to remove the Share with one tap. It now shows the same question as the Share view's Remove (what they lose, or that the Invite is cancelled), with Remove and Keep on the same message. After the confirm the DM shows "Removing" without its buttons while Plex is called, so a second Remove tap does nothing. Extend tapped meanwhile says the Share is being removed because you chose Remove (or because its date passed, when the hourly check is the one removing it, or because you chose Retry after its date passed). A confirmed Remove tapped while the hourly check is removing that Share says so, and the hourly check skips a Share a Remove tap is already removing.
- **TV Fixes show which Sonarr episode they hit**: the Auto-fix confirm and the Admin's Fix menu show a short checking line, then the Sonarr episode the number resolves to (for example `Sonarr: S01E03 "Title"`), or say that Sonarr could not be checked or does not have it, before anything is deleted. The result text carries the same title. The episode picker also refuses a number past the season's episode count.
- **Fixing one episode of a multi-episode file**: when one file holds two or more episodes (for example S01E01-E02), Redownload, Mark failed and Auto-fix delete the file for all of them, so Usher now searches every episode the file held, not just the one reported, and its "new file is ready" message waits until all of them have a file again. The result line names the other episodes. If a Fix times out after some of its episodes got a file back, the Progress card and the DM say which episodes are still missing instead of "no new file imported".

### Fixed
- **A report being sent is filed even if you start another one meanwhile**: while Seerr was slow to take a report, a new /issue or Report a problem in another chat cleared or replaced the draft it was being filed from, so it answered "Lost conversation state" and filed nothing, or filed an empty report on the newer report's title. A report now files the title, type and words it had when you sent it.
- **A failed reply after a Ticket or comment exists no longer asks you to run the command again**: when Telegram refused or timed out the "Reported as ticket #N", Reply result or "Added your comment" message, the bot answered "Please run the command again." although the Ticket or comment was already there, inviting a duplicate. The reply is now tried once more without quoting your message, and a second failure is only logged.
- **A forged X-Forwarded-For line no longer picks the login-throttle address behind a proxy**: with `TRUSTED_PROXIES` set, only the first X-Forwarded-For line was read, so behind a proxy that adds its own line instead of extending the client's, the client's line chose the address the login limits counted (and a client's X-Forwarded-Proto line could mark a plain request secure). Every line is now read in order, and X-Forwarded-Proto uses the value the proxy set.
- **A Remove on one Share no longer blocks Remove or Keep on another**: the guard that ignores a second tap while a Remove runs was one flag per person, so a Remove on another Share's card, or Keep on it, was swallowed or told "Removing now" while a different Share was being removed. It is now kept per Share.
- **A command meant for another bot no longer stops your flow in a group**: a bare /weather (with no @botname) typed in a group counted as ours and ended an unfinished /issue or /request. In a group only this bot's own commands, or ones addressed to it, end a flow.
- **The panel no longer shows old settings while Usher is restarting**: after a Restore, opening the panel showed the pre-restore settings with live forms until the shutdown. While a restart is pending every panel page (the login page aside) now shows a short "Usher is restarting" page with no form and a link to the panel instead of saying Refresh, and a second Restore submit gets the same page.
- **A flow in one chat no longer acts on a flow in another**: the draft of an /issue or /request is kept per person, not per chat, so a report left at its description step in the DM, then a group /issue that picked another title, filed the DM's text against the group's title, and with Auto-fix deleted that title's file. Each report and request now belongs to the chat it was started in (an invite runs in the Admin's DM only, so none can replace it): once one started in another chat replaces it, its next step files and deletes nothing and says so, for example "That report was replaced by one you started in another chat.", with the back button of the Hub it was started from, if any, and a /cancel there ends only that chat's flow, or says it is already sending while that chat's own report or Request is still being filed. A command or a Hub button still ends only the flows of the chat it was sent in, and a command in a group, even one meant for another bot, also no longer stops a Plex sign-in waiting in the DM or a Reply prompt open there.
- **A Ticket reply or comment goes to the Ticket asked for in that chat**: with Reply (or the Admin's Close with comment) on one Ticket in the DM and then on another in a group, the DM's text was posted on the group's Ticket, and for the Admin closed it. The same went for the "What's still wrong?" comment after an Auto-fix. Each prompt now takes text only from the chat it was asked in; /cancel or a timeout in the other chat leaves it alone, and text typed there is answered "That reply prompt was replaced by one you opened in another chat." instead of being dropped.
- **The movie Auto-fix confirm names the movie**: the "This will delete the current file" confirm for a movie named no title. It now starts with the movie it will delete, for example `Radarr: Alien (1979)`, and the Admin's Fix menu shows the same line for a movie Ticket. When the title cannot be read it says `Radarr: couldn't check which movie this is.` The Fix menu shows only the line of the Ticket's kind: "Radarr: not configured." or "Sonarr: not configured." when that arr is not set up, and "Couldn't check which file this is." when the Ticket cannot be read.
- **A restore that fails partway now restarts the app**: when a Restore had already replaced settings.json and a later file (the database or the key) failed, the app kept running on its old in-memory settings with no restart, so a later Save from the panel could write them over what was restored. It now restarts, shows a short page with no settings form (the reason and the snapshot folder go to the log, not the page), and a settings save or password change that arrives between the restore and the restart is not written: it answers that Usher is restarting, and reloads nothing.
- **Wrong current passwords on the change-password form are limited and logged**: 5 wrong answers in 5 minutes from one session now get a 429 until the window passes, shown on the Account tab like the other password errors, and each wrong answer is written to the audit log. The check, the password verify and the failure count run one at a time, so a burst of parallel guesses gets the same 5 tries, and a right guess inside the burst after the limit gets the 429 too. The login's password-hash upgrade also no longer blocks the bot while it hashes.
- **Overlapping Auto-fix submits cannot exceed the daily limit, and a removed allowlist entry stops a pending confirm**: the daily count was read before the Fix ran and logged after it, so two reports confirmed together could both run past the limit. The use is now reserved when the Fix starts and given back if it did not run, and a report confirmed after the person was taken off the Auto-fix list is filed without the Auto-fix and says so.
- **A double tap on a confirm is caught even after a command in another chat**: the guard that stops a second tap on Send invite, Request or an Auto-fix choice from filing twice was keyed on a counter that a command typed in another chat also moved, so a second tap after such a command filed a duplicate. It now follows the report, request or invite itself.
- **A Cancel button tapped while a report, Request or Invite is sending says so**: it answered "Cancelled" while the send went on. It now says it is already sending, as a typed /cancel does, and the send is marked as running from the first moment of the tap.
- **The Share view's Remove shows it is working**: its confirm now shows "Removing..." without buttons while Plex is called, and a Keep or second Remove tapped meanwhile does not interrupt it.
- **Close with comment says the Ticket was left open**: when the Reply prompt was ended or replaced while the comment posted, the answer now says the Ticket stayed open, and no longer claims a newer reply is active when none is.
- **Restore result pages no longer say Refresh**: the pages come from a POST, where a refresh resubmits the restore; they link to the panel instead.
- **The "Stopped" notice stays out of groups**: the notice that a command stopped an unfinished flow is sent in a private chat only.
- **Dismissing the new-Plex-login banner says when it was not saved**: a skipped save answers 503 with a reason, the dismissal is not kept in memory, and the banner stays visible and shows that reason.
- **An error clears only its own chat's flow, and an errored Request for someone stops**: the clean-up after an unexpected error cleared the user's drafts, reply prompts and a DM /link sign-in in every chat, and cleared the mark that a /request was a Request for someone, so the rest of that flow went on as the Admin's own Request. It now clears only what belongs to the chat the error happened in, and the Request for someone refuses to go on without its person.
- **A cancel failure on /requests no longer breaks the message, and only your own Request is cancelled**: the reason shown when a Cancel failed was put into the message unescaped, so a reason with a `<` made Telegram refuse the edit. It is escaped now. For a non-Admin, the Cancel button checks that the Request is theirs before it deletes (when Usher can read the Request), instead of leaving that to Seerr.
- **A malformed Seerr webhook answers 400, not 500**: a body that is valid JSON but not an object, or whose notification type is not text, no longer crashes the handler.
- **Access asks no longer use up a slot of the Admin's button history**: the DM that carries Approve and Ignore was recorded in the Admin's three-message history although its buttons never need it, which could push a real menu out.
- **A typed /cancel while something is sending no longer says "Cancelled."**: during an /invite, /request or /issue submit that was already going out, /cancel answered "Cancelled." while the invite, Request or report was still sent. It now says it is already sending and leaves the send alone (and no longer drops that send's double-tap guard), and that answer leaves no timeout behind to say the flow "timed out" after the send finished. A timeout also does nothing once its flow has ended. After a Broadcast's Send, a typed /cancel from the Admin used to get no reply; it now says, in the Admin's DM, that the broadcast is sending and can't be cancelled.
- **An expiry set while sending an Invite now reaches the person**: a Share Expiry picked on the Invite's confirm card was stored before the person accepted, with no Plex username, so the reminder three days before never went to them and, when the Share was already gone on the date, their Link stayed. The hourly expiry check now reads the Share listing while any Expiry lacks a username and stores the username once the listing shows it.
- **A slow Invite no longer acts on a newer one**: when Plex was slow to answer Send invite and you started another invite meanwhile (Approve on an Access ask, the Hub's Invite or a typed /invite), the first one finishing marked the newer ask approved and told that person they were invited before any Invite went to them, applied the newer invite's expiry to the first person, and wiped the newer invite's draft. The first send now acts only on its own invite and leaves the newer one alone, and its double-tap guard only covers its own invite.
- **Request for someone no longer turns into the Admin's own Request**: a refused Request it instead tap, or a /request typed in another chat, cleared the person picked while the confirm still read "Request X for Person?", and tapping Request then filed it under the Admin. Request now files for the person the confirm named; when the flows of the confirm's chat were ended since it was drawn (a command, or a Hub button that starts something new, there), it files nothing, and if that tap still reaches the flow it says the Request for someone was ended. A request started in another chat replaces the DM's, whose confirm then files nothing and says so. A Request it instead tap refused because a request is open, or because the title is already available or requested, also keeps the pick made before the confirm. A group's own request never names the person picked in the DM.
- **A slow report keeps its Auto-fix Progress card**: starting a new /issue (or Report a problem) while an earlier report with Auto-fix was still finishing meant the earlier report's confirmation never became a Progress card, and two reports finishing together could swap cards. Each report now attaches its own.
- **A burst of over 250 Tautulli additions in one second no longer stalls new content**: when more than 250 recently added items shared one added-at second, each poll re-read the same 250 and nothing later was ever recorded. The poll now takes the whole second in one go, so the next poll moves on.
- **Admin login survives a flood from the same address**: behind a reverse proxy without `TRUSTED_PROXIES` (or on a shared network address), 20 failed logins from anyone made every login return "Too many failed attempts", the Admin's correct password included. A browser that has signed in before now carries a signed known-device cookie (180 days, HttpOnly, SameSite Strict, retired by a password change except in the browser that made it) and skips the shared address limits, using its own limit of 5 failures per 5 minutes instead. A new browser can still be locked out until the flood stops, so set `TRUSTED_PROXIES`. Usher logs a warning once when it sees `X-Forwarded-For` from an address outside `TRUSTED_PROXIES`.
- **Spreading failed logins over many IPv6 addresses no longer gets free guesses**: the login limits now key an IPv6 client by its /64 (an IPv4-mapped address by its IPv4 address), so rotating addresses inside one network no longer gives unlimited guesses; audit lines keep the full address. 100 or more failed logins in 5 minutes across all addresses now also block every login from a browser without the known-device cookie until they age out; a browser that signed in before keeps working, a new one waits. Only a login that checked the password counts toward this, so malformed input cannot hold new browsers out, and changing the password re-issues the known-device cookie so the browser that changed it keeps working.
- **Subscriptions say so when Subscription DMs are off**: with Subscription DMs turned off on the server, the bell on a detail card, the "Added to your Subscriptions" answer and the empty Subscriptions list still promised a DM. They now say Subscription DMs are off on this server (the Subscription stays stored).
- **An expired menu stays expired after the hourly clean-up or a restart**: the sweep that frees old button records could empty a person's record, and the bot then treated all their old menus as live again, so a stale Remove or Mark failed confirm became tappable. With no record, a menu now works only when the message was sent or last edited in the last 6 hours; an older one answers "This menu has expired. Run the command again." The same holds after a restart.
- **Odd login, setup and password-change input is refused instead of an error page**: a file part in place of the username, password or setup token gave a 500 on the login and setup forms; login now counts it as a failed login and setup answers 400. A form value that declares a charset such as utf-7 and decodes to an unencodable character is now a failed login or a CSRF mismatch, and changing the password to one with a character that cannot be stored shows the form error. The forms also accepted a username of any size, and each failed login kept it in the lockout table and wrote it to the log; a username over 128 characters (other than the Admin's own saved one) is now refused as a failed login (counted on the address limit) without being stored, and audit lines cut the username to 128 characters. Setup says an unencodable username cannot be stored instead of calling it too long.
- **A login in flight no longer survives a password change**: a login that was verifying the old password while the Admin changed it could still be signed in with a session at the new password version. The change now waits for a login in flight, so that session carries the old version and is signed out by the change.
- **A forwarded Digest button works only for the Admin and Linked users**: tapping a Digest entry's detail button from a forwarded copy now gives a stranger the same "DM me /link first" alert as browsing the Digest, and no Seerr lookup runs.
- **An orphaned Sonarr import no longer stalls new content**: a Sonarr import whose episode Sonarr no longer has failed the whole poll on every tick. It is now skipped with a warning (read again for 6 hours first, as with a failed history lookup), and the others in the poll are recorded.
- **A command in a channel no longer raises in the flow reset**: a channel post carrying a command has no user, and the "most recent command wins" step failed on it; it now ignores such updates.
- **A slow submit no longer wipes or blocks a newer /request or /issue**: when Seerr was slow to answer a Request or report and you started another /request or /issue meanwhile, the first one finishing cleared the new one's list and draft, and the new one's confirm was silently ended. The finishing submit now leaves a newer flow alone, and its double-tap guard only covers its own flow.
- **Share expiry buttons**: Retry on a failed Share expiry alert now stays date-checked, so a Share you extended since is no longer removed by a later Retry tap; it says when the Share ends and leaves it. A second Extend tap (or one on an old reminder) no longer adds another 30 days; it says the date it already moved to. A reminder whose Share was removed, or whose expiry was cleared, now says it is out of date (the Share was removed or its expiry was cleared) instead of saying nothing was removed. Retry on a failed removal alert now also re-checks the date right before removing and marks the Share as being removed, and an Extend tapped while a Share is being removed says "This Share is being removed now because its date passed."
- **Share expiry buttons work again**: Extend, Let it end, Remove now and Retry on the Share expiry DMs were refused with "Use the most recent message" once any newer menu or Ticket DM had been sent to the Admin, so the Share was still removed on its date. They now always work. The Ticket DM and card buttons History, Reply, Fix and Close (which only open a prompt or sub-menu) get the same fix. Mark Failed deletes the file, so it keeps the check, and so do Redownload, the Close sub-menu's own buttons, Back and the post-Fix questions.
- **Cancel during a Broadcast Send no longer lies**: tapping Cancel while Send was already running edited the preview to "Cancelled. Nothing was sent." while the Broadcast went out to everyone. Cancel now answers "Already sending." and leaves the Sending note alone. A typed /cancel at that moment says the Broadcast is already sending too.
- **A re-link no longer files a newer /request you never confirmed**: when a Plex re-link interrupted a Request and you started another /request meanwhile, finishing the re-link could file the newer one. It now files exactly the Request that was interrupted, or says you started a new /request and files nothing.
- **Unlinked people and removed Shares stop getting notices**: after /unlink, Follow pings and Subscription notices still went to the person (their Follows and Subscriptions stayed stored). They now go only to people who currently have a Link; the stored Follows and Subscriptions come back on a re-link. Removing a Share (/uninvite, the Share view or the Share expiry) now also unlinks the holder, matched by Plex username, so the Digest, Follow pings and Subscription notices stop with their Plex access, unless that username is still on another Share. A Share the Share view finds already gone drops its Expiry row and unlinks the holder like any removal.
- **The Notices card and Follow wording say when a switch is off on the server**: the Daily digest line showed your own setting even when the Admin has the Digest off, and Automatic follows showed "on" with no Tautulli linked, so you could opt in and nothing arrived. The card now says "off on this server" for those and does not offer the button. With follow pings off, the card, the Follow toast and the empty Follows list say new-episode pings are off on this server instead of promising pings.
- **The Share expiry reminder states the real days left**: the 3-day reminder now says how many days are actually left instead of always "about 3 days".
- **An older list no longer replaces or ends the newer flow**: tapping a title on an older /trending list while a /request is open now answers "That list is out of date" instead of starting over with that title, and a tap that is refused or overtaken also stops a leftover Request-it-instead title from skipping the already-available check later. Tapping a title on an older /issue search list no longer ends the report you have since started, and tapping an old /trending entry that is already available no longer ends an open /request.
- **Long status and alarm text no longer breaks /status, Hub Status or alarm DMs**: a Radarr or Sonarr health item listing many titles pushed the message past Telegram's 4096-character limit, so Hub Status stayed on "Checking connections...", typed /status gave the generic error and the alarm DM was retried every 5 minutes without arriving. Each health line is now cut to a sane length and the whole message is capped with a "(+N more lines)" tail, never inside an HTML tag or entity; /status caps its Health section on its own, so Free space, Plex server and Now playing stay when Health is long.
- **The Admin's wider views stay out of group chats**: in a group, /tickets, My requests, Request for someone and /help or /start showed the Admin everyone's Tickets with playback details, everyone's Requests with names, the Linked user list and the connection status, for the whole chat to read. In a group the Admin now sees the same view a User sees (own Tickets and Requests, no playback details, no Request for someone, and /help without the connection status, which points to /status in a DM), including after a Fix or Back on a Ticket card, but still acts with the Admin's own powers (Reply, Close with comment, Back and cancelling a Request need no Link). DMs are unchanged.
- **A new /issue report no longer reuses an old draft**: after /issue was cut short (by another command, a Hub button or a timeout), the next report could inherit the old one's season and episode, "Search ... instead" suggestion or Request it instead title. A movie Auto-fix could then record a season and episode, so the warning that a Fix already ran was skipped for 30 days. Every new report now starts from a clean draft.
- **Follow and Request remaining seasons on cards in a group**: a show's detail card sent in a group chat never offered Follow or Request remaining seasons, even to a Linked user, because Usher looked up the group instead of the user the card is for. It now uses that user, as the Plex watchlist button already did.
- **Request remaining seasons and a resumed Request get a Progress card**: filing the remaining seasons from a detail card or availability notice, and a Request resumed after relinking Plex, filed the Request but sent no Progress card, so nothing tracked the download or raised its SABnzbd priority. Both now send the same card as a normal Request, and a TV Request resumed after relinking Plex names its seasons in the confirmation.
- **Progress card from "Request for someone" now updates**: the card for a Request the Admin made for someone never showed Approved, Declined, Failed or Cancelled, and the picked user's Cancel in My requests did not find it, because the card was stored under the Admin. It is now stored under the user it was made for (it still appears in the Admin's chat), and the Admin's own Request of the same title no longer flips it.
- **Upgrades and Fixes are no longer announced as new content**: a quality upgrade, a Redownload or Fix, or any re-import of a title already imported before sent Followers "New on the server" and listed it in the Digest as added. Usher now counts an import as new only when Sonarr or Radarr has no earlier import of that episode or movie and no earlier file-deleted record, so a title that came in by Library Import and was then upgraded or Fixed is not announced either. With Tautulli linked and Sonarr or Radarr configured, an item Tautulli lists is skipped when Sonarr or Radarr holds an import dated more than 10 minutes before the item's newest import, or any file-deleted record (a title that came in by Library Import and was then upgraded or Fixed has only that delete as evidence). The one exception is an Upgrade delete within 10 minutes after the item's first import, so a new title is announced however late Plex lists it, and one upgraded within 10 minutes of its first import is still announced. If the history lookup fails, that item is read again on the next poll; after 6 hours the Sonarr and Radarr source skips it and moves on, and the Tautulli source announces it.
- **Small wording and double-tap fixes**: the Admin's Fix menu for a whole-season Ticket shows the refusal instead of Redownload and Mark failed. The Admin's repeat DM says Mark Failed deletes the current file. A second tap on Send in a Broadcast leaves the Sending note as it is.
- **Follow pings are not repeated after a crash**: each show's episodes are marked pinged as its pings go out, so a crash between shows no longer pings the earlier ones again.

## [0.20.2] - 2026-11-14

### Changed
- **New look**: a new app icon, a flashlight lighting a pool on the floor with a play symbol in it, and the same art as the bot's profile photo.
- **Welcome screen**: the "What can this bot do?" screen a new user sees before tapping Start now says what Usher does, in its own voice ("Hi, I'm your Usher..."), and the profile page has a matching short description. The bot sets both, and its profile photo, at every startup, so they always match the code; the photo is uploaded again only when it changes. The welcome picture is set once in BotFather; the README's "Bot profile and welcome screen" section has the steps.

## [0.20.1] - 2026-11-14

### Changed
- **Automatic follows**: when one daily pass follows several shows for a user at once (as on the first pass after they Link or switch automatic follows on), they get one summary listing the shows, with a numbered 🔕 Unfollow button for each of the first 25, instead of one message per show. A pass that follows a single show still sends the single message.
- **Menu order**: the command menu and the /start and /help list now run /admin (the Admin only), /request, /tickets, /account, then /help. /admin used to come last and /account first.

## [0.20.0] - 2026-11-14

### Added
- **Plex watchlist**: a detail card has a ➕ Plex watchlist button for anyone with a Link, the Admin included. It finds the title on Plex's side by its TMDb id (a Plex Discover title search, keeping only an item whose ids include that TMDb id, so a remake with the same title is never picked) and adds it to your own Plex watchlist with your own Plex sign-in. When Plex has no match it says so and suggests adding it in Plex, and adds nothing. A Plex sign-in that is no longer valid gets the usual sign-in-again prompt.
- **Share expiry**: the Admin can give a Share an expiry date. The Invite's confirm card has a Never / 7 days / 30 days / 90 days row (Never is the default), and a Share's view has a ⏳ Set expiry button with the same choices and a Clear button, so an existing Share or a pending Invite can get one later. The Shares list marks each Share that has one with "⏳" and the date, and the Share view shows it. Dates are kept in the database, so they survive a restart and travel in a backup. Three days before the date the Admin gets a DM with Extend 30 days, Let it end and Remove now, and a Linked holder gets one telling them to ask the Admin for more time. On or after the date the bot removes the Share by itself (the same removal as /uninvite) and tells the Admin; a Share already gone is forgotten quietly. A removal that fails is retried every hour, and the Admin is told at most once a day, with a Retry button.
- **More like this**: a detail card has a 🔁 More like this button. It lists Seerr's recommendations for that title, or its similar titles when there are no recommendations, as a list like Trending (paging, detail cards and the request buttons). When both are empty it says nothing similar turned up. Linked users and the Admin only.
- **Browse by genre**: the Trending list has a 🎭 Genres button. Pick Movies or Shows, then a genre from Seerr's list, and the genre's titles open as a list like the other Trending lists, with paging, detail cards and the request buttons. Linked users and the Admin only, like the rest of Trending.
- **Request for someone**: the Admin's Requests Hub has a 👥 Request for someone button. Pick a Linked user from the list (8 to a page), then make the Request the usual way. Seerr saves it as that user and checks their own permissions and quota, so they get the normal Requester DMs. The confirm names them and shows their quota, and a quota or permission refusal names them too. Other users never see the button.
- **Request remaining seasons**: a show's detail card and its "available" notice gain a ➕ Request remaining seasons button for Linked users, shown only when at least one season can still be requested. The confirm lists those seasons (and your quota), and Send asks Seerr for every season not already available or requested, as you. When nothing is left it says "Nothing left to request", and a quota or permission refusal gets the same message as a normal Request.
- **Auto-retry of failed Requests**: when Seerr reports a Request failed, Usher retries it in Seerr by itself after 1 hour, then 6 hours, then every 24 hours, up to 3 tries by default. Before each try it checks the Request, and a Request that is no longer failed (or already retried by the Admin) is dropped without a message. The Requester's "failed" DM says when the next try is, and after the last try they get one message that it needs the Admin. The Admin's failed alarm says auto-retry is on and keeps its Retry button. The web admin panel's Telegram tab has a switch (on by default) and the number of tries (1 to 5). Waiting retries survive a restart.
- **Auto-fix repeat detection**: when a replacement file comes back as the same release that was just removed, the Progress card and the completion DM say it is a repeat. A Reporter's repeat gives back that day's Auto-fix use when the daily limit is on (an Admin's own Fixes are never given back). Fix history is kept 30 days instead of 2.
- **Ask the Admin to try a different release**: after a repeat, the Reporter gets an "Ask the Admin to try a different release" button. One tap DMs the Admin the Ticket and the release that came back, with Mark Failed first; a second tap says "Already sent to the Admin", even after a restart. The Admin's own repeat DM carries Mark Failed directly.
- **Blocklist on a repeat**: a new Auto-fix switch in the web admin panel, off by default, makes Usher run Mark Failed by itself once when a Reporter's Auto-fix comes back as a repeat. The Reporter is told a different release is being tried and the Admin is told what was blocklisted. Admin Fixes never trigger it. If it can't run (title busy, Ticket resolved, Mark Failed failed), the Admin gets a DM saying why.
- **Pointless retry warning**: when a Fix already ran on the same movie or episode in the last 30 days, the Auto-fix offer warns that another will likely grab the same file, says which Fix ran and how long ago, and offers Report to Admin first and Try auto-fix anyway second. The plain report button is now called Report to Admin.
- **Coming this week**: the Requests Hub has a 🗓 Coming this week button listing the episodes airing and movies releasing in the next 7 days (from Sonarr and Radarr), each under its day and 10 to a page. Linked users get an "Only what I follow" button that keeps just the shows they follow. A service that is not set up is left out; with neither, the message says so.
- **Automatic follows**: with Tautulli linked, a daily job Follows shows a Linked user has watched 2 or more episodes of in the last 30 days (matched by Plex username). The first automatic Follow of a show sends one message with Unfollow; a Follow you removed is never added back, and the switch under Account, 🔔 Notices now turns it off. The message follows the Follow pings switch in the web admin panel.
- **Tautulli feeds new content**: with Tautulli linked, the Follow pings and the daily digest use Tautulli's recently added list instead of Radarr and Sonarr imports, so titles added by hand count too. Items Tautulli can't match to a TMDb id are skipped. Unlinking Tautulli goes back to Radarr and Sonarr without repeating anything already seen.
- **Tautulli new content fixes**: a season or show that Plex lists as one row now records every episode in it, up to 250 new items are handled per check so a big batch finishes over a few checks, and an item Plex has not matched to TMDb yet is tried again for up to 6 hours instead of being dropped. Linking Tautulli starts from where Radarr and Sonarr last read, and a failed check no longer moves the other source's place.
- **Daily digest**: Linked users can opt in (Account, then 🔔 Notices) to a daily "New on the server" message listing what was added the day before: movies first, then shows with how many new episodes, each with a ▶️ Watch now button or a button that opens its detail card. A day with nothing new sends nothing. It is off for everyone until the Admin turns on "Send the daily Digest" and picks the hour (the server's local time) in the web admin panel's Telegram tab, where Digest DMs also has its own switch. Notices also holds a switch for automatic follows (on by default).
- **Follow a show**: Linked users can tap Follow on a show's detail card or on its "available" notice and get a ping for each new episode, with a ▶️ Watch now button when the title is in Plex. Episodes that land together arrive as one ping, and each episode is only ever pinged once. Follows are listed with Unfollow under Follows in the Requests Hub. The Admin can switch Follow pings off in the web admin panel (Telegram tab, Notifications). New episodes are found by checking Radarr and Sonarr imports every 15 minutes.
- **Watch now**: the "available" DM to the Requester and the Subscription notice gain a ▶️ Watch now button that opens the title in Plex. It appears once Seerr has a Plex link for the title; without one the notice is sent as before.
- **Tautulli**: link Tautulli in the web admin panel (URL, API key, Test, Save, Remove the saved key) and see its version or error in /status.
- **Playback details on Tickets**: with Tautulli linked, the Admin's new-Ticket DM and Ticket card show how the Reporter last played that title (player, platform, direct play or transcode, video and audio codecs, date). Left out when there is no matching play; never shown to the Reporter.
- **Popular here this week**: with Tautulli linked, the Trending list gains a category of the server's most watched movies and shows over 7 days, as titles only (no names, no play counts). Titles Tautulli can match to TMDb open detail cards and Requests as usual.
- **My stats**: with Tautulli linked, /mystats (and a My stats button in the Trending list) shows your plays and watch time for the last 7 and 30 days and your most watched titles.
- **Now playing**: with Tautulli linked, the Admin's Status lists who is playing now, with a Stop button on each stream (confirm first, with or without a message to the viewer).
- **Inactive Shares**: with Tautulli linked, the Admin Hub's Shares list gains a 💤 Inactive button listing Shares that haven't watched for 60 days or more (changeable in the panel's Tautulli tab), or never, each opening the usual Share view with Remove.
- **Service alarms**: the Admin gets a DM when Radarr or Sonarr reports a new warning or error (with its wiki link), and when a disk drops below a free-space limit (default under 10%; an optional GB limit counts too, whichever is hit first, 0 leaves it off, set in the panel's Telegram tab). One DM per problem, one more when it clears. Notices are left out, and a disk both apps report counts once. Each alarm has a panel switch, and /status gains Health and Free space lines.
- **Plex offline alarm**: the Admin gets a DM when the Plex server goes offline (plex.tv says so, or Tautulli if linked) after two checks in a row, and one more when it is back. It needs the Admin's Plex link; without it the check is skipped and /status says so. Panel switch in the Telegram tab, and /status shows Plex online or offline.
- **Download controls**: with SABnzbd connected, the Admin Hub gains a ⏯ Downloads button showing whether SABnzbd is paused, its speed, limit and what's left, with Pause, Pause 30 minutes, Resume and speed limit buttons (25%, 50%, 75%, No limit). A percent limit tells you to set SABnzbd's maximum speed first when it has none.
- **Ask for access**: when Seerr rejects someone's Plex sign-in while they link, the failure message offers 🙋 Ask for access. After they confirm what the Admin will see (their Telegram name and Plex username and email), the Admin gets a DM with Approve and Ignore, saying whether that email already has a Share. Approve opens the Invite flow at the Library picker with the email filled in, and sending the Invite tells the person to accept it in Plex and link again. Ignore drops the ask without telling them. One open ask per person, none for 7 days after an Ignore, at most 10 open at once, and asks older than 30 days are pruned.
- **Broadcast**: the Admin Hub gains 📣 Broadcast. The Admin types a message, sees a preview with Send and Cancel, and it goes out as plain text under a "📣 From the Admin" header to every Linked user except the Admin, at about 25 messages a second. The preview is edited into a report of how many got it and how many couldn't be reached (for example, they blocked the bot). A restart mid-send carries on without messaging anyone twice, and finished broadcasts older than 30 days are deleted.

### Fixed
- **Group chat menus belong to one person**: in a group, a button on a menu the bot sent to someone else now does nothing and shows "This menu isn't yours". It used to run as the person who tapped and show their own lists in the group. Menus in direct messages work as before.
- **Report a Ticket buttons are versioned**: every button in the Report a Ticket flow (Cancel, search again, Season, Episode, Issue type and both Auto-fix questions) now belongs to one report, so tapping an old menu after starting a new /issue says the context changed instead of cancelling or moving the newer report along.
- **Small bot fixes**: a Broadcast preview's Send and Cancel now say "That preview is old" and do nothing when tapped on a draft you have since replaced, instead of sending the newest draft. A Ticket on a whole show (season 0 from Seerr) now gets its playback lines. The Plex alarm and /status say the linked Plex account owns no server instead of "unexpected error". "1 day" reads singular in the Inactive Shares list, the access-ask refusal and the quota line. The Popular button on an old Trending list after Tautulli is unlinked shows a short notice instead of nothing. The Auto-fix completion DM drops "Yes, close it" while the bot's own retry is running.
- The Seerr Ticket no longer says the file was removed when an Auto-fix was skipped or failed; a comment now says what happened (a fresh download started, skipped for the limit or a busy title, ran without a search, or failed), and a failed Auto-fix still gets the Reporter a reply.
- A bot token Telegram rejects, or one with spaces, non-ASCII characters or an absurd length, no longer stops Usher: the Admin page stays up with a note on the Telegram tab, and such a token is refused at save and in setup.
- A mistyped service URL (for example a non-numeric port) is refused at save, in setup and by Test; one already saved turns off only that service instead of stopping Usher.
- A Digest hour of 0 saves again on the Telegram tab, an unreadable login or setup form is a 400 instead of a server error, and the New Plex Sign-In check stays quiet with an unusable Seerr URL.
- Trending (the /trending command, its Requests Hub button, category, page and detail buttons) is now for Linked users and the Admin only; anyone else is told to /link first. Popular here this week and the My stats button follow the same rule, and a forged tap on Popular is refused.
- The admin login lockout now holds against a burst of parallel attempts, and the login and first-run setup pages refuse oversized or compressed form bodies.
- Restore runs one at a time, so a double-clicked Restore can no longer overwrite the pre-restore snapshot.
- The Webhook tab's Test works when `WEBHOOK_BIND` is set to one specific address.
- A crafted non-ASCII cookie or Authorization header is refused instead of causing a server error.
- The Admin's ❌ on a stale /requests list no longer deletes a Request that was approved in the meantime.
- Approved, declined and failed events change only the requester's Progress card, not other users' cards for the same title, and a Request still waiting for approval keeps its card past 24 hours.
- Subscribe and Ask the Admin no longer show an error when Seerr or the Arr apps are slow, and a long /subscriptions list always sends.
- Non-admins tapping an Admin-only Ticket button now see "Admin only."; double taps no longer send duplicate messages; commands addressed to another bot in a group no longer end Usher's flows.
- The Account Hub says when a Link can no longer be decrypted, instead of "Linked as".
- When two Telegram accounts share one Seerr account, the newest Link gets the DMs.
- An old "Ask the Admin" claim no longer blocks a new Ticket that reuses its id.
- Overlapping settings saves no longer fail with a server error.
- Setting `DATA_DIR` now moves the database too in the published image.

### Changed
- The CSRF cookie is HttpOnly.
- Fix results name the service problem ("Radarr isn't responding") instead of an exception class.
- The relink button reads "Sign in to Plex again", and Request confirmations promise a DM only when Request updates to requesters are on.
- The Ask the Admin DM warns that Mark Failed deletes the current file.
- README and /help now list Now playing, Popular here this week, /mystats, the Reporter's playback details, Ask the Admin, Follows, the Digest, Coming this week, Downloads, Broadcast and access asks. The privacy line names every plex.tv use, and the Docker note says `WEBHOOK_BIND=127.0.0.1` needs host networking or a proxy on the same host.
- README, Unraid template and `.env.example`: corrected first-run and webhook-secret steps, the full list of Seerr events to enable, and what `USHER_ENCRYPTION_KEY` does. The Unraid template now restarts the container after Usher's own restarts.

## [0.19.1] - 2026-11-12

### Fixed
- A command sent while a slow step of a flow is still running no longer lets that
  step bring the flow back to life afterwards, so your next message is no longer
  swallowed by the flow you left. A Ticket Reply started in that window no longer
  leaves a stale reply target behind, and a Plex sign-in started in that window
  no longer starts polling for a flow you already left.

## [0.19.0] - 2026-11-12

### Added
- The Auto-fix and SABnzbd tabs show a "Remove the saved key" box next to a
  stored Radarr, Sonarr or SABnzbd API key; ticking it and saving clears the key.

### Fixed
- Cancelling a TV Request from /requests now closes its Progress card with
  "Request cancelled." when it is the only waiting card made for the same
  seasons. Cards made before this update are left as they were.
- The abandoned, complete and timed-out messages for a Fix an Admin ran now
  name that Fix (Redownload or Mark Failed) instead of calling it Auto-fix.
- The bot token is replaced with a placeholder in log output once it is loaded from
  settings. If Telegram rejects the token at startup, the log now says so in one
  line instead of printing an error message and traceback.
- A Test with the API key field left blank no longer sends the saved key to a
  URL other than the saved one. Seerr, Radarr, Sonarr and SABnzbd Test now ask
  you to type the key again for the new URL.
- Mark Failed now blocklists the release that produced the file on disk (the
  grab matching the newest import) instead of the newest grab, which could be a
  later download still in flight. When that release can't be identified,
  nothing is blocklisted and the final reply says so.
- "Your open tickets" no longer lists other people's Tickets for a user whose Seerr
  account can manage or view all Issues; the list is now limited to the user's
  own.
- "Your requests" no longer lists other people's Requests (with Cancel buttons
  on their pending ones) for a user whose Seerr account can manage or view all
  Requests; the list is now limited to the user's own.
- The logged-in Settings page no longer shows the bot token, Seerr, Radarr,
  Sonarr or SABnzbd API keys or the webhook secret. A stored secret shows an
  empty field with "Already set"; saving with the field blank keeps the stored
  value, and the Telegram, Seerr, Auto-fix and SABnzbd Test buttons use it.

## [0.18.1] - 2026-11-12

### Changed
- The daily-limit notice when creating a Ticket and the Auto-fix intro in the
  Admin panel now say Ticket instead of issue.

### Fixed
- Backup and restore now use the encryption key file Usher actually runs with,
  so a custom ENCRYPTION_KEY_PATH is included in the backup and restored in
  place instead of a stray copy in the data folder.
- The Fix timeout message no longer tells a Reporter to check Sonarr or Radarr,
  which only the Admin can open.
- When a Request or Ticket action expires before you finish re-linking, the
  message now points you to the command that restarts that action (/request,
  /issue or /tickets) instead of always naming /issue and /tickets.
- Shutting down Usher now closes the SABnzbd connection too.
- After a Plex sign-in finishes or times out, the "Didn't work?" button no
  longer treats the old sign-in as still in progress.
- Finishing or cancelling /issue no longer resets the counters that retire old
  Request and Invite confirm buttons, so an older confirm card cannot submit a
  newer Request or send a newer Invite.
- When creating a Ticket, a comment or a Request times out after Usher sent it,
  the message now says it may have gone through and to check before trying
  again, instead of "try again in a minute", so you look before filing a
  duplicate.
- Container logs no longer print the bot token or the SABnzbd API key in
  request URLs, and finishing first-run setup now restarts Usher into
  full mode instead of hanging.
- The first-run setup page no longer shows a bot token, Seerr API key or Admin
  Telegram id that were set from the environment. It says "Already set" and
  keeps the stored value when you leave the field blank.
- Progress cards now update from Seerr webhooks (Approved, Available,
  Declined), Subscriptions fire, and Open in Seerr opens the title page, even
  when Seerr sends the TMDb id as text, which its default template does.
- The Notify-me button on a title card now works instead of saying the menu is
  from an older message. Approve, Decline and Retry on the Admin's Request messages keep
  working after 6 hours or newer messages. A button from a different chat is no
  longer mistaken for a live one.
- Linking again after a revoked Plex sign-in no longer unlinks you first, so a
  plex.tv outage cannot leave you unlinked. The Plex sign-in link and code are
  only shown in a private chat, and the "Didn't work?" button only acts while a
  sign-in is in progress.
- A Fix whose file delete timed out after Radarr or Sonarr had already removed
  the file no longer stops with "couldn't delete file". Usher checks the file is
  gone and still triggers the new search.
- Replying to or resolving a Ticket from a button no longer loses your comment
  when a /request or /invite prompt is open. Usher now asks you to finish or
  /cancel that first.
- The Webhook tab no longer shows a Seerr URL ending in /admin when the Usher
  Admin UI URL was saved with /admin on the end. That URL never reached the
  webhook, so no Seerr event was processed. The same URL cleanup now backs the
  startup message, and the bad-URL error names the "Usher Admin UI URL" field.
- A long Ticket description or comment with line breaks no longer makes
  Telegram reject the message. Cut-off text now closes its formatting, so the
  Ticket detail, History and Back open again, and a very long comment or new
  Ticket still reaches the Admin's DM.
- A resolved Ticket now shows Status: Resolved and offers only Reply, and a
  Fix tapped from an older message on a resolved Ticket is refused instead of
  deleting the current file again.
- Cancelling a movie Request from /requests now closes its Progress card
  with "Request cancelled." instead of leaving it on "Waiting for approval".
- Typing a command in the middle of /issue, /request, /invite or /link now
  tells you the unfinished flow was stopped, instead of dropping it silently.
- Tapping a number in /trending now runs the same checks as a search: a movie
  already in Plex or a blocklisted title says so and keeps the list, and a
  movie in Plex offers the 4K copy when you may request it.
- Ticket messages now reach the right person even when their Seerr Display Name
  differs from their Plex name. A Display Name can no longer hide a Ticket
  message or send it to someone else, and the Admin is not messaged about their
  own comments.
- Restoring a backup now restarts Usher promptly. Once a restart is scheduled,
  the Admin panel refuses saves ("Usher is restarting. Refresh in a moment.") so
  they cannot overwrite the restored settings, and an unfinished /link sign-in
  no longer holds the restart up.
- A Fix on one episode no longer shows another episode's download percent, or
  spends its one-time SABnzbd speed boost on that other episode's download.

## [0.18.0] - 2026-11-11

Hubs: a short command menu with one button message per area.

### Added
- **Hubs.** The command menu now lists only /account, /request, /tickets,
  /help, and /admin for the Admin. Each opens one message of buttons for
  its area. Flows started from a Hub end with a back button to it, plus
  Try again when a step fails. Every command that left the menu still
  works when typed, including ones that take an argument.
- **Account Hub (/account)** shows the Link state with a Link or Unlink
  button.
- **Requests Hub (bare /request)** with New request, My requests, Trending
  and Subscriptions. `/request <title>` still searches straight away.
- **Tickets Hub (/tickets)** with Report a problem and the ticket list (My
  tickets for a User, Open tickets for the Admin).
- **Admin Hub (/admin, DM only)** with Invite, Shares and Status. The Share
  list pages with Prev/Next. Anyone else gets "Admin only."; the Admin in a
  group gets "DM me /admin", and /invite, /uninvite and /status now answer
  the same way.
- **Approve, Decline and Retry on Admin Request DMs.** A pending Request DM
  gets Approve and Decline, a failed one gets Retry, and both get an Open in
  Seerr link when a Seerr public URL is set. A tap checks the Request's
  status in Seerr first, so a Request handled elsewhere is left alone. When
  the Admin is the requester, their own failed-Request DM carries Retry and
  Open in Seerr too.
- **/invite explains Plex "already sharing".** The reply names /uninvite and
  the Plex web app instead of a generic failure.

### Changed
- **A submitted Request keeps its result on the flow message**, and the
  Progress card arrives as a new message.
- **Admin Fix progress goes on a new Progress card.** The Ticket card shows
  the Ticket again with its buttons, and the card header names the Fix
  (Redownload or Mark Failed) instead of always saying Auto-fix.
- **Typed /uninvite matches page 8 at a time** with Prev/Next, like the
  Share list, instead of asking for a longer name.
- **Copy says Ticket and Subscription.** The panel toggles read "Ticket
  DMs" and "Subscription DMs" (settings keys unchanged), the bot's
  Subscription list and empty state say Subscriptions, and backup notes
  say "the database" instead of "mappings". User-facing em dashes are gone.
- **Log lines and job names say "Progress card"** where they used to say
  request watch. Best-effort Telegram and file calls that fail now log the
  error at debug level instead of passing silently.
- **Web UI address placeholders** use documentation-range addresses.
- **aiohttp 3.14.4.**
- The database gains two add-only columns on `pending_autofixes`
  (`reply_markup`, `action_name`), created on first start. No data changes.

### Fixed
- **The Progress card keeps its keyboard** on auto-fix progress edits, so
  "⬅️ Tickets" no longer disappears on the first update.
- **A new-Ticket DM keeps its History button** after a Fix starts and you
  go Back.
- **Double taps on Reply or Close with comment** no longer start the flow
  twice.

## [0.17.3] - 2026-10-02

Dependency refresh.

### Changed
- **aiohttp 3.14.3 and cryptography 50.0.2.** Existing backups and stored
  Plex tokens carry over unchanged.

## [0.17.2] - 2026-08-21

Honest install docs.

### Fixed
- **README no longer claims a Community Applications listing.** Usher was
  never submitted to CA; the Unraid section now walks through adding the
  repo as a template repository instead.

### Changed
- **The published image is the documented install path.** A `docker run`
  block using `cajunflavoredbob/usher:latest` leads the install section,
  `docker-compose.yml` pulls that image by default (building from source
  is the commented-out alternative), and first-run setup is factored into
  one section shared by every install path.

## [0.17.1] - 2026-08-17

Terser admin panel.

### Changed
- **Admin panel copy rewritten in a terse, direct voice.** Notes are one or
  two short sentences; parentheticals are gone; the webhook section points
  at Seerr's settings instead of enumerating every event name (the bot's
  startup connection check still names anything missing).

### Removed
- **The progress-cards toggle.** Card edits are silent, so they never
  belonged in the notification controls; cards are simply always on. A
  saved `tg_progress_cards` key in settings.json is ignored.

## [0.17.0] - 2026-08-17

Admin provisioning and notification controls.

### Added
- **`/invite`** (admin, DM-only): share the Plex server with an email or
  Plex username straight from the bot: a per-invite library checklist
  (all libraries pre-selected, tap to exclude, e.g. the 4K sections), an
  explicit confirmation showing exactly what will be shared, then the
  Plex invite is sent from the admin's own linked account. Seerr picks
  the new user up on their first Plex sign-in.
- **`/uninvite`** (admin, DM-only): revoke a share or cancel a pending
  invite, with a live lookup, disambiguation when several shares match,
  and an explicit confirm step.
- **Notification controls** in the admin panel (Telegram tab): per-class
  toggles for requester request updates, admin new-request notices, the
  failed-download alarm, issue DMs, availability-watch notifications, and
  the morphing progress cards. All default on. Silencing a class stops
  its DMs (events that fire while it's off are not replayed later); the
  cards toggle is paint-only, so queue boosting and download tracking
  continue underneath. The requester's failure DM drops its "admin has
  been notified" claim when the admin alarm is off.

### Changed
- Progress pollers tick every 10s (was 20s) for snappier card updates.
  The arr RefreshMonitoredDownloads nudge stays throttled to one per 15s
  per arr, and Telegram edits still fire only when the line changes.

## [0.16.2] - 2026-08-17

Live progress that tracks reality, and a search fix for punctuated titles.

### Fixed
- **Searches containing commas (or any reserved URL character) work.**
  Seerr rejects raw reserved characters in the query string, so a verbatim
  title like "Goodbye, Lara" failed outright; queries are now fully
  percent-encoded. The no-matches message also nudges toward spelling and
  fewer words, since TMDB search is strict.
- **Progress cards no longer lag minutes behind the download.** Three
  causes fixed together: pollers tick every 20s instead of 45-60s; each
  tick asks Radarr/Sonarr to sync with the download client
  (RefreshMonitoredDownloads) instead of waiting out their own schedule;
  and when SABnzbd is configured the card reads the job's LIVE state
  directly from it: real percent and time left while downloading, then
  "📦 Post-processing (Extracting)…" and "📥 Importing…" instead of the
  old frozen 95% during unpack and import. Multi-file grabs aggregate
  across their downloads, a failed download shows an honest "waiting for
  another release" holding line instead of stranding, and a card the
  webhook just finalized can no longer be overwritten by a stale progress
  edit.

## [0.16.1] - 2026-08-16

### Fixed
- **Admin-triggered auto-fixes now morph their progress card.** 0.16.0
  only attached the morphing card on the /issue flow's own confirmations;
  fixes started from the /tickets Fix menu enqueued the poller without a
  card message, so nothing ever showed replacement progress. The Fix
  outcome message is now the card, same as /issue.
- Sonarr queue progress falls back to the series' queue records when a
  grab carries no per-episode ids (season packs), instead of showing
  "Searching" while the download runs.


## [0.16.0] - 2026-08-16

Discovery, availability watches, and live download progress.

### Added
- **`/trending`**: browse Trending, Popular Movies, Popular Shows, and
  Upcoming as text-forward numbered lists with one-tap category switching.
  Every result is immediately requestable (the tap drops straight into the
  /request flow) and carries the same 🖼 poster/detail cards as search.
  Lists are TMDB-driven only: nothing surfaces other users' requests or
  activity.
- **Availability watches**: detail cards on titles that aren't available
  yet grow a 🔔 "Notify me when available" button; `/subscriptions` lists
  your watches with one-tap unwatch. Watches are strictly private
  (nobody can see anyone else's, or that anyone else has one) and
  one-shot: consumed on the first availability event, so re-grabs and
  auto-fix replacements can't re-fire them.
- **Morphing request cards**: the /request confirmation message now edits
  in place through the download's life: waiting for approval → approved
  and grabbing → live percent and time-remaining from Radarr/Sonarr →
  ✅ available (or declined/failed), driven by a background poller plus
  the Seerr webhook events. Auto-fix confirmations morph the same way
  while the replacement downloads; the interactive completion/timeout DMs
  are unchanged.
- **SABnzbd integration**: a new admin tab (URL, API key, connection
  Test) with an **auto-bump priority** option: Off / High / Force. When
  enabled, any download this bot caused to be grabbed (requests and
  auto-fixes) gets its SABnzbd queue priority raised automatically, once
  per download.
- The bot now **registers its Telegram command menu at startup** (with an
  admin-scoped variant including /status), so new commands appear in the
  menu without touching BotFather (0.15.0's /request shipped invisible
  because the menu was last set by hand long ago).
- Search/browse detail buttons are labeled 🖼 instead of ℹ️, which
  rendered confusably close to the numbered pick buttons.


## [0.15.0] - 2026-08-16

Media requesting. Users can now ask for movies and shows through the bot,
not just report problems with them.

### Added
- **`/request`**: search, pick, and request media, submitted to Seerr as
  the linked user so Seerr's own permissions, quotas, and auto-approve
  rules apply (the bot adds no gate of its own). `/request <title>` skips
  the prompt. Movies confirm in one step with a quota preview ("4 of 10
  requests left in the current 7-day window"); TV gets a multi-select
  season keyboard that marks already-available or already-requested
  seasons and only offers what a request would actually cover. Outcomes
  are stated honestly: approved-and-grabbing vs waiting-for-approval vs
  quota exceeded vs already requested vs nothing-left-to-request.
- **`/requests`**: your requests with live status (pending / grabbing /
  declined / failed / available) and one-tap cancel for still-pending
  ones; the admin sees everyone's, with requester names.
- **Request lifecycle DMs** via the Seerr webhook: requesters hear when
  their request is approved, declined, available, or failed; the admin
  gets new-request and auto-approved notices plus failure alerts. Enable
  the request events on Seerr's webhook (the Webhook tab's help text lists
  them). Search results in `/request` also annotate availability up front
  so nobody burns a tap on something already in Plex.
- The `/issue` flow's "that title isn't in Seerr's library yet" dead end
  now offers **Request it instead**, jumping straight into the request
  flow with the title carried over.
- **Search pagination**: one Seerr fetch of up to 20 results rendered as
  pages of five with Page N navigation (paging is a pure re-render, no
  extra queries).
- **Detail cards**: every search result has an ℹ️ button that posts a
  dismissable card with the poster (when one exists), rating, type,
  availability, and a synopsis, so users unsure by name alone can check before picking.
  The pick list itself stays text-only.
- **4K requests**: users whose Seerr permissions allow 4K get a ✨ 4K
  option on the confirm screen, and a title that's already available in
  standard quality passes through to a 4K-only confirm instead of
  dead-ending (unless the 4K copy is also covered). Known limitation: the
  TV season picker marks availability on the standard track, so
  re-requesting a standard-available season in 4K still needs the Seerr
  UI.

Robustness built in from the start: stale menus from an earlier /request
toast instead of acting on the newer flow, detail cards can't crowd out
the live pick list, request webhooks resolve the requester by Seerr user
id (display names are user-editable), the season picker mirrors Seerr's
per-tier drop rules exactly, and an admin who never ran /link still gets
request lifecycle DMs, including download failures.

- **/status now checks the Seerr webhook agent**: it reads Seerr's webhook
  notification settings and flags a disabled agent or missing event types
  (upgraded installs predate the request events, and a miss silently
  drops every issue/request DM). The startup DM carries the same line.
- Cancel taps on /requests acknowledge instantly and report outcomes on
  the re-rendered list (a slow Seerr could previously outlive the
  callback's validity and turn a successful cancel into an error DM);
  /request shows typing/working states at its slow hops like /issue does;
  TV confirmations report the seasons Seerr actually granted when it
  skipped already-covered ones.

## [0.14.2] - 2026-08-16

### Fixed
- The top-bar Log out button sits on the same line as the version and theme
  toggle instead of riding lower (it inherited the generic button's top
  margin).

## [0.14.1] - 2026-08-16

### Fixed
- **The admin UI renders cleanly on phones.** Below 640px the settings tabs
  spread across a single full-width row (no wrap, attachment to the panel
  preserved), page and card padding tighten, and text inputs bump to 16px so
  iOS Safari no longer zooms the page when a field is focused.

## [0.14.0] - 2026-08-16

The project is now **Usher** (formerly Hermes). Upgrades are in-place: old
settings keys, `HERMES_*` environment variables, and passphrase-wrapped
backups from earlier versions are still read.

### Changed
- **Renamed to Usher** across the bot, web UI, images, docs, and Unraid
  template. Published images move to `cajunflavoredbob/usher` (Docker Hub)
  and `ghcr.io/cajunflavoredbob/usher`.
  - `settings.json` upgrades transparently: `hermes_public_url` is read as a
    fallback and written back as `usher_public_url`.
  - `USHER_ENCRYPTION_KEY`, `USHER_PUBLIC_URL`, and `USHER_WEBHOOK_SECRET`
    replace the `HERMES_*` names; the old names still work.
  - Wrapped backups now use a `USHER-BAK1` header and a `.usher-backup`
    extension; restoring `HERMES-BAK1` / `.hermes-backup` files keeps
    working.
  - Session and CSRF cookies are renamed, so everyone is signed out of the
    admin UI once after upgrading.
  - New Plex links are authorized as "Usher"; devices linked earlier keep
    showing "Hermes" in Plex's authorized-device list until relinked.
- **The admin UI is now themed with Dracula Pro variants**: Van Helsing
  (near-black, blue accent) by default, with a light/dark toggle in the top
  bar that switches to Alucard (light, purple accent). The choice persists
  in the browser and applies before first paint.

### Fixed
- The active settings tab now meets the panel squarely instead of floating
  over the panel's rounded corner, and the Seerr sign-in warning banner
  moved inside the Seerr panel so the attachment holds when it appears.

## [0.13.0] - 2026-08-16

Hardening across security, backend reliability, UX, and maintainability. No
breaking changes; existing settings and backups load unchanged.

### Security
- **CSRF tokens are now HMAC-signed and bound to the session.** The bare
  double-submit cookie could be planted by anyone able to set a cookie on
  the origin. Tokens now carry an HMAC over the session cookie's signature,
  so a token minted for one session (or none) can't be replayed against
  another. Cookies rotate transparently on login and password change.
- **Login no longer blocks the event loop or lets a username-rotating flood
  bypass throttling.** Password verification runs off-thread, a per-IP
  aggregate cap is checked before any PBKDF2 work, and throttle eviction
  prefers non-locked buckets so a flood can't evict (and reset) a locked
  bucket.
- **Backup restore enforces an upload size cap and a per-member
  decompression cap.** Multipart uploads bypass aiohttp's `client_max_size`,
  so the streamed read is now bounded (413 past 32MB) and each zip member's
  declared decompressed size is checked before it is read, closing a
  zip-bomb OOM vector.
- **Restore writes secrets with 0600 permissions** instead of leaving
  `settings.json` and the mappings DB world-readable on the host volume, and
  the settings temp file is created 0600 up front rather than chmod-ed after
  the rename.
- **Session logout is now a CSRF-protected POST with server-side
  revocation**, so a captured cookie dies at logout instead of surviving its
  full TTL.
- **Audit log entries sanitize control characters** so an attacker-supplied
  username or forwarded-for hop can't forge log lines, and only IP-parseable
  forwarded-for hops are trusted.
- **The first-run setup token fails closed** when its file is unreadable
  (503) instead of skipping the admin-creation check, and an empty token
  file regenerates rather than disabling the check.
- **Backup passphrases have a minimum length**, and `/admin` responses carry
  `Cache-Control: no-store` so intermediary caches can't retain credentials.

### Reliability
- **Sonarr fixes match on season AND episode and reject a null-season
  payload**, so a malformed issue can no longer delete an episode file from
  the wrong season.
- **HTTP calls carry a total per-attempt deadline** on top of the per-phase
  timeouts, and Radarr/Sonarr/Plex 2xx bodies are shape-checked, so a
  drip-fed or garbage-but-200 response can't hang or crash a handler.
- **The Seerr per-user client cache uses per-token creation locks**, so one
  slow sign-in no longer stalls every other user's cache hits; retired
  clients are reliably closed on shutdown and a longer close grace covers a
  full retry chain.
- **Settings and backup work runs off the event loop** (settings saves,
  backup VACUUM/zip, passphrase KDF), and restore serializes against live DB
  writes so a write can't land between the DB swap and WAL cleanup.
- **Autofix bookkeeping tables are pruned** on startup and daily instead of
  growing for the life of the install.
- **Hot-reloaded clients close after a grace period** instead of killing
  in-flight requests, and shutdown cancels those timers instead of hanging
  up to 90 seconds.
- **The HTTP server starts before the connection probes**, so `/healthz` and
  the webhook receiver are reachable immediately on boot.

### UX
- **Conversation timeouts now fire and notify** even when the flow was
  abandoned at a button step (the message-only timeout handler never ran for
  callback-driven flows), so /issue, ticket reply, and resolve-comment
  prompts explain the timeout instead of silently swallowing later text.
- **Non-text replies get an actionable prompt** (a screenshot sent as a
  description no longer vanishes), and an unhandled error surfaces a
  last-resort "please run the command again" message instead of a silent
  dead end.
- **The episode picker paginates**, so long-running seasons no longer exceed
  Telegram's keyboard limit and strand a dead menu; a season with no episode
  list falls through to whole-season selection.
- **Follow-up and admin surfaces are consistent:** the admin Redownload/Mark
  Failed menu states that it deletes the current file, decrypt-failed users
  get the same remedy everywhere, specials render as `S00Exx`, the resolve
  flow guards against a double-tapped close, and connection-status text
  renders correctly (it was showing literal Markdown asterisks).
- **Non-admins get an actionable message** when Seerr isn't configured
  instead of a placeholder admin URL.

### Maintainability
- Consolidated duplicated literals behind named constants (client-close
  grace, keyboard widths, password/passphrase minimums) and a shared
  `json_or_raise` helper; refreshed README, the Unraid template, and stale
  comments/docstrings to match current behavior.

## [0.12.2] - 2026-07-18

### Fixed
- **Follow-up DMs no longer claim "All seasons" on a single-episode
  ticket.** Seerr sends the affected season/episode only in the
  issue-created webhook's `extra` array; comment and resolved payloads
  carry neither it nor problemSeason/problemEpisode. Those handlers fed
  the absent value to `format_scope_label`, whose absent -> "All seasons"
  rule is correct for the created event but wrong for follow-ups, so a
  comment on a Season 6 Episode 9 ticket announced "All seasons".
  Follow-ups now resolve the ticket's real scope through the API
  (new `followup_scope_label`) and render no scope line when it cannot
  be determined - a missing line beats a wrong one. Season 0 still
  renders "All seasons": zero means whole-series, None means not sent,
  and that distinction is the bug.

## [0.12.1] - 2026-07-13

### Fixed
- **The 0.12.0 image crash-looped on startup** (`ModuleNotFoundError:
  fsutil`): the Dockerfile copied a hand-maintained list of root modules,
  and the two modules added in 0.12.0 (`fsutil.py`, `procutil.py`) were
  never added to it. The COPY is now a glob (`*.py`), and the release
  workflow gained an image-level import smoke test that runs BEFORE any
  push - pytest runs from the repo checkout, so it structurally cannot
  catch packaging failures like this one.

## [0.12.0] - 2026-07-12

Broad hardening pass over v0.11.27 across security, backend reliability, UX
consistency, and code hygiene.

### Removed / internal hygiene
- Dead whole-season auto-fix chain removed (`auto_fix_season`,
  `SeasonSearch` trigger, `season_files_present`, the season branch of
  `PendingAutofix.is_complete`) - no caller ever produced a season-shaped
  poll; DB columns kept for a future real implementation.
- The 6-hour auto-fix timeout has one source of truth: the store default
  and both user-facing texts now derive from `AUTOFIX_TIMEOUT_HOURS`.
- `schedule_clean_exit` deduplicated into a new root `procutil` module
  (was a verbatim copy in webui and bot.shared); the Seerr client's
  five pasted client-selection branches collapsed into `_client_for()`;
  the six drifting "can't be decrypted" messages collapsed into one
  shared constant.
- The twelve-entry `_foo = foo` alias block in `bot/shared.py` is gone;
  every caller uses the public names.
- Stale comments/copy fixed: webui route-table docstring, frozen
  `X-Plex-Version` (now the real app version), Back/Fix submenu docstrings.
- Dead code removed: unused `WEBHOOK_MAX_BYTES` const duplicate,
  `login_with_plex`'s discarded cookies return, `TvSeason.name` and the
  Specials naming logic, `PlexUser.id`/`email` (a gratuitous PII fetch
  nothing read), the never-assigned `"autofix"` user_data key.
- Consistency: Seerr/Radarr/Sonarr URLs get the same save-time validation
  as the public URL; all root modules log under the `usher.*` namespace
  so filtering catches the API clients; unparseable callback data is
  logged instead of silently dropped; hand-edited string ids in the
  autofix allowlist are coerced to int on load (they previously never
  matched).

### Added
- **Dismissible "New Plex Sign-In" warning on the Seerr tab.** When Seerr's
  `newPlexLogin` setting is enabled, any Plex account with access to the
  Plex server becomes a Seerr user by signing in through the bot's /link.
  The admin panel now checks the setting (async after page load; silent
  when Seerr is down, unconfigured, or too old to have the key) and shows a
  dismissible banner explaining the exposure. A dismissal persists until a
  check observes the setting OFF, so the warning only ever returns on an
  off -> on transition - never on restarts or upgrades.

### Changed
- One object, one name: all user-facing copy now says **ticket** ("Reported
  as ticket #N", "Ticket #N closed", "New ticket #N", comment/timeout DMs);
  "issue" remains only as the problem description ("what's the issue?").
- Back is not Cancel: ticket submenu buttons now read "⬅️ Back" (they
  return to the detail view); real cancels are consistently "🛑 Cancel".
- The /issue flow checks the full link state at ENTRY (missing, token-less,
  and decrypt-failed each get their correct message) instead of dying at
  submit with a misleading "lost conversation state" that discarded the
  typed description. The stale "/link <username>" copy is gone (/link
  takes no username).
- A failed ticket-detail load now says so, with no action buttons - it
  previously rendered a healthy-looking view with live Fix/Close buttons
  over data it never loaded. Detail views are also length-capped like the
  list (newline-safe truncation under Telegram's 4096 limit).
- Typing indicators on the three slow reads (ticket list, title search,
  submit) so the bot no longer looks frozen.

### Fixed
- **The webhook self-test can no longer exfiltrate the secret.** It built its target URL from the attacker-influenceable Host
  header and sent the real webhook secret in Authorization - blind SSRF
  plus secret leak. It now posts to `http://127.0.0.1:<port>/webhook/seerr`
  unconditionally; the receiver lives in the same process.
- **Password changes now kill every outstanding session.**
  Session cookies were stateless 7-day HMAC tokens, so a stolen cookie
  survived a password rotation. Cookies now embed a `password_version`
  that bumps on every change; old sessions die instantly, the changing
  admin's own session is re-issued in place, and pre-0.12.0 cookies count
  as version 0 (still valid until the first change - no forced logout on
  upgrade).
- **Unencrypted backups require explicit acknowledgement.**
  A blank-passphrase backup is a plain ZIP holding encryption.key, the DB
  it decrypts (all Plex tokens), and settings.json (admin hash, API keys,
  bot token). The form now spells that out, and the server refuses the
  download unless a passphrase is set or the "I understand the risk"
  checkbox is ticked.
- **Both unauthenticated tracking maps are bounded.** The
  login throttle no longer mints a bucket for every key it merely checks,
  drops empty buckets, and caps tracked keys at 4096 with expired-then-
  oldest eviction; the webhook's rejection-log sampler sweeps expired
  entries and caps at 1024 sources. Combined with socket-peer
  keying, a spray of forged headers can no longer grow either map at all.
- **A garbage 2xx from Seerr no longer masquerades as a retryable failure.** `execute()` only guarantees the status code; every Seerr
  response body is now parsed through a shape guard that raises
  `AmbiguousResponseError` on empty/HTML/misshapen bodies. Critically,
  `create_issue` - where the issue is already created by the time the body
  is read - now says "check Seerr before retrying to avoid a duplicate"
  instead of inviting a retry, and a missing `id` can no longer produce a
  `.../issues/None` URL plus a NOT NULL crash on the poller insert.
- **`/tickets` is honest about truncation.** `list_issues` now
  returns Seerr's full matching count from `pageInfo`, and the header reads
  "showing 25 of N; manage the rest in Seerr" instead of claiming "All open
  tickets (25)" while issues 26+ were invisible.
- **Sonarr Mark Failed pages history until the grab is found.**
  A churn-heavy episode could push the grabbed event past the newest 20
  records, silently skipping the blocklist and re-grabbing the exact
  release Mark Failed was meant to bury. Now pages up to 250 records deep.
- **The per-user Seerr client cache is race-free.** Concurrent
  cache misses for one token both authenticated and the loser's client
  leaked; get-or-create now runs under an async lock. Evicted/expired
  clients are retired and closed after a 60s grace period instead of
  immediately, so a request another coroutine has mid-flight on the old
  client isn't killed with a confusing transport error.
- **Raw titles can no longer kill a flow mid-edit.** The issue
  flow's season/type screens and the link-success message used
  `parse_mode="Markdown"` with unescaped Seerr titles / Plex display names;
  a title like `M*A*S*H` or `[REC]` made Telegram reject the send and wiped
  the flow - worst case the link-success message, where the link was already
  stored but the user saw nothing and retried. All three now use the
  HTML + `html.escape` pattern the rest of the bot already uses.
- **Destructive admin actions are double-tap-proof.** With
  `concurrent_updates(True)`, a second tap on Redownload / Mark Failed /
  Close / the auto-fix confirm ran in parallel: double delete+blocklist+
  search, duplicate pending rows and DMs, duplicate Seerr issues. Fix
  actions now edit to a working state (stripping the buttons) before any
  network call, the issue submit has a per-user in-flight guard, and direct
  close drops a racing second tap.
- **Fixes on the same title are serialized.** A new per-media
  in-flight set (`type:tmdb_id`) covers both the admin fix path and user
  auto-fix, so two triggers for the same movie/episode can't interleave
  delete/blocklist/search (where the second blocklist could mark the first
  fix's fresh grab as failed). The second trigger gets "another fix for
  this title is already running" instead.
- **Expired keyboards now say so.** Mid-flow keyboards outlive
  their 10-minute conversation by hours in chat history; a tap used to hang
  the Telegram spinner with no feedback. A terminal catch-all handler
  (registered last) answers any unclaimed callback with an "expired" toast
  and strips the dead keyboard.
- **Text-awaiting flows can no longer capture each other's input.** Tapping "add a comment" (resolve DM) or "Reply" / close-with-
  comment mid-/issue put two conversations in a text-awaiting state, and
  the issue flow silently swallowed the comment as its description. Those
  entry points now check a conversation registry and ask the user to finish
  or /cancel the active flow first (in a new message, so the button stays
  usable). The relink-resume issue executor got the same guard: a new
  /issue started mid-relink owns the draft, so the interrupted report is
  not auto-submitted over it.
- **One corrupt DB row can no longer kill the autofix poller.**
  `list_pending_autofixes` parsed every row's `expected_episode_ids` JSON in
  one comprehension, so a single garbage cell raised on every 60s tick and
  permanently stopped all completion/timeout DMs. Bad rows are now skipped
  and logged individually; the batch continues.
- **A corrupt `timeout_at` no longer creates an immortal zombie fix.** A parse failure on the timestamp - the only time bound a fix has -
  left the row pending and re-polled forever. It is now treated as timed
  out and exits the poll set through the normal marked path.
- **Backups now capture uncheckpointed WAL data; restores are atomic.** The store runs in WAL mode, but backup zipped the bare
  `mappings.sqlite`, silently missing recent commits (links, pending fixes)
  and risking a torn mid-checkpoint copy. Backup now snapshots via `VACUUM
  INTO`. Restore wrote over live files non-atomically; it now writes each
  file via temp+fsync+rename and removes stale `-wal`/`-shm` sidecars so
  SQLite can't replay the old database's log into the restored file.
- **First-boot key/secret writes are crash-safe.** A torn
  `encryption.key` write crash-looped the container on every boot
  (`Fernet(key)` raises SystemExit) until the file was deleted by hand.
  New `fsutil.atomic_write_bytes/text` (temp -> fsync -> rename -> parent
  fsync, 0600 before rename) now backs `encryption.key`, the session
  secret, the Plex client id, and the setup token.

### Added
- **Schema version stamp + full-table migrations.** Migrations
  previously reconciled only `user_mapping`; `pending_autofixes` and
  `autofix_events` relied on `CREATE TABLE IF NOT EXISTS`, which never
  updates an existing old-shape table - any column drift meant a permanent
  "no such column" poller kill. `_migrate_schema` now reconciles all three
  tables against their expected column sets and stamps `PRAGMA
  user_version` (schema version 1) so future migrations can branch on it.
- **Arr lookups can no longer select the wrong media for deletion.** `get_movie_by_tmdb` / `get_series_by_tvdb` took `items[0]` of the
  filtered lookup without verifying the ID matched. Radarr/Sonarr silently
  ignore unknown query params (the v0.11.25 `/history` bug proved it), so an
  ignored filter would have fed an arbitrary title into the
  blocklist+delete+re-search workflow. Both lookups now scan the response
  for the requested tmdbId/tvdbId and return None on no match - fail-safe in
  front of an irreversible delete.
- **Login throttle can no longer be bypassed with X-Forwarded-For.** `client_ip()` trusted the client-forgeable XFF header, so
  rotating it on each `/admin/login` attempt landed in a fresh throttle
  bucket forever. The socket peer is now the key unless it belongs to a
  configured trusted proxy (`TRUSTED_PROXIES` env, comma-separated CIDRs),
  and then the XFF chain is walked right-to-left past trusted hops so a
  client-prepended spoof can't win. `X-Forwarded-Proto` (Secure-cookie
  detection) gets the same trust gate, and the webhook's unauthenticated-
  request log sampling now keys on the same hardened value.

### Added
- **Plaintext-admin startup warning.** When the HTTP server
  binds a non-loopback address with no trusted proxy configured, startup
  logs a warning that the admin password and cookies are LAN-visible. New
  README section "Securing the admin UI" documents the reverse-proxy and
  loopback+SSH-tunnel setups; `TRUSTED_PROXIES` added to the compose example
  and Unraid template (advanced).

## [0.11.27] - 2026-07-12

### Added
- **Interrupted actions resume automatically after a re-link.** When a
  revoked Plex token gates an action mid-flow (submitting an issue, closing
  a ticket, adding a comment, replying to a ticket), the bot now stashes
  what the user was doing and picks it back up as soon as the sign-in
  completes: "▶️ Picking up where you left off..." followed by the original
  action running with the fresh token. Typed comment text is preserved, and
  an interrupted issue submit keeps its whole draft (media, type,
  description) - nothing gets re-asked. Markers expire after 30 minutes
  (matching the link flow's own window), are consumed before executing so a
  failure can't double-fire, never contain tokens, and a voluntary /unlink
  abandons them - only the recovery-button path resumes.

## [0.11.26] - 2026-07-12

### Fixed
- **Revoked Plex tokens now get a guided re-link instead of a false "Seerr
  isn't responding".** Seerr reports a dead Plex token on `/auth/plex` as a
  500 "Unable to authenticate." - which the retry classifier read as
  transient, so every user-token action (submit issue, close, comment,
  /tickets) answered "try again in a minute" for an error no retry can fix.
  `_as_user` now converts that (and 401/403) into `PlexTokenInvalidError`,
  and every surface catches it with a one-tap recovery: "Unlink & sign in
  again" clears the dead session and drops the user straight into the
  platform-choice step of the existing /link flow (consent is implied by
  the tap). Genuine Seerr outages keep the transient classification.

### Changed
- **Resolve-flow and timeout copy no longer refers to "the admin" in the
  third person when the admin is the one in the flow.** The comment prompt,
  comment acknowledgement, and auto-fix-timeout DM now use admin-appropriate
  wording ("I'll add it to the issue" / "Want to add a note to the issue?")
  when the recipient is the admin.

## [0.11.25] - 2026-07-12

### Fixed
- **Mark Failed now blocklists the right movie's grab.** The Radarr client
  filtered history with `movieId=` on the paginated `/history` endpoint - a
  param Radarr silently ignores (its filter is `movieIds`, plural) - so it
  actually fetched the newest 20 events across the whole library and marked
  the most recent grab it found there as failed, whichever movie it belonged
  to. Meanwhile the target movie's release was never blocklisted, so the
  triggered re-search re-grabbed the exact same file. Now uses the per-movie
  `/history/movie?movieId=` endpoint, which also finds grabs older than the
  newest 20 events. Sonarr was unaffected (`episodeId` is a real filter
  there).

## [0.11.24] - 2026-06-17

Three issue-notification improvements.

### Fixed
- **TV notifications now show the affected season/episode (or "All seasons").** The new-issue, comment, and resolved DMs read `issue.problemSeason`/`problemEpisode` - but those are *REST API* field names; the Seerr *webhook* delivers the affected season/episode in the top-level `extra` array (`Affected Season` / `Affected Episode`). No handler read `extra`, so the scope silently dropped and a TV issue looked identical whether it was one episode or the whole series. A new `extract_affected_se` parses the `extra` array (falling back to `problemSeason`/`problemEpisode` for custom webhook templates), and `format_scope_label` renders a human-readable line under the title: `Season 1, Episode 5` / `Season 1` / `All seasons` (Seerr's season 0 / absent = whole series). Movies show no scope line. The raw `extra` shape is logged once per process so the field names can be verified against a live payload.

### Added
- **📜 History button on new-issue and comment notifications.** A comment DM showed a single comment in isolation; if a reply arrived later, buried in chat history, there was no way to see the conversation. Both the new-issue and comment messages now carry a History button that opens the full ticket detail (with the reply thread added in v0.11.23). The comment DM shows History always and Reply only while the ticket is open.

### Changed
- **Clearer auto-fix description.** The `(Auto-fix triggered by reporter.)` line appended to an auto-fix issue now explains what auto-fix does: that the current file was removed and a fresh download started automatically, and that it can take a while to finish and reappear in Plex.

## [0.11.23] - 2026-06-16

The ticket detail view showed only the original submission - no replies.

### Fixed
- **Tapping a ticket now shows the full reply thread.** `get_issue` parsed the issue's `comments` array but kept only `comments[0]` (the original report, used as the description) and discarded every later comment, so the detail view had no thread to render. `get_issue` now splits the array: `comments[0]` stays the description, and the rest is parsed into a new `IssueListItem.comments` list (author, message, timestamp). The detail view renders these under a "Replies:" section, oldest-first, each line showing the commenter and relative age. The thread is capped at the 20 most recent comments (with a "last 20 of N" note) so a long conversation can't push the message past Telegram's ~4096-char limit. No new Seerr request - same `get_issue` call, previously-discarded data.

## [0.11.22] - 2026-06-16

Two issue-conversation bugs: a reporter's follow-up comment never reached the admin, and tapping Reply destroyed the issue announcement it was attached to.

### Fixed
- **A reporter's follow-up comment now notifies the admin.** `handle_seerr_comment` only ever DMed the reporter and bailed out entirely when the commenter *was* the reporter (`commenter == reporter -> skip`), so when a user replied to the admin's reply on their own ticket, nobody was notified - the admin never saw the follow-up. The handler now routes to the *other* party in the conversation: the reporter is notified when someone else comments (unchanged), and the admin is notified when the reporter (or a third party) comments. Whoever wrote the comment is never notified about their own comment, and when the admin is also the reporter they're DMed once, not twice. The Reply button still appears only while the ticket is OPEN.
- **Tapping Reply no longer erases the issue announcement.** `tk_reply_start` and `tk_close_with_comment_start` called `edit_message_text`, overwriting the entire message (issue title, type, reporter, description) with the "Send the reply text..." prompt. They now strip only the inline buttons (`edit_message_reply_markup(None)`, the same call the button gate uses) and send the prompt as a separate message, so the announcement stays on screen for context while you type.

## [0.11.21] - 2026-06-13

HTTP idempotency and retry-correctness cluster. The retry layer treated every request as safe to retry, so a flaky network could silently duplicate side effects.

### Fixed
- **Non-idempotent requests (POST/PATCH) are no longer blindly retried.** `execute()` wrapped every method in `with_retry`, so a `create_issue` / `add_issue_comment` / `resolve_issue` POST that hit a timeout or 5xx after the server had already processed it got retried - posting a duplicate ticket or comment. Retry safety is now derived from the HTTP method (`IDEMPOTENT_METHODS`): GET/HEAD/PUT/DELETE retry on any transient failure as before; POST/PATCH retry **only** when the request provably never reached the server (a pre-send connect error) or was rejected before processing (429). A post-send timeout or a 5xx on a non-idempotent call now raises instead of risking a duplicate. Callers can override with `execute(..., idempotent=True/False)`.
- **`with_retry` now catches `httpx.ReadError` / `WriteError`.** Connection resets mid-response previously slipped past the retry/wrapping layer and surfaced as a raw httpx error with no friendly message; they're now handled like other transport failures (retried for idempotent calls, surfaced cleanly for non-idempotent ones).
- **A 3xx response is treated as an error, not success.** The clients don't follow redirects, so `classify_response`'s `< 400` check passed a 3xx through as if it carried a usable body; an unexpected redirect (e.g. an http->https bounce from a misconfigured base URL) now raises a permanent error naming the status.
- **500 is retryable; 501 is not.** `RETRYABLE_STATUSES` omitted 500 despite the comment claiming the standard 5xx transients. 500/502/503/504 (and 408/429) now retry for idempotent calls; 501 Not Implemented stays permanent.

## [0.11.20] - 2026-06-13

Settings-durability cluster: an unsafe shutdown of the host could silently wipe the admin config.

### Fixed
- **`settings.json` writes are now crash-safe.** `_write` previously wrote a temp file and atomically renamed it, but never `fsync`'d the data before the rename or the parent directory after. On an unsafe shutdown (the host losing power mid-write) the rename could reach disk before the contents, leaving a truncated `settings.json`. The temp file's contents are now flushed and fsync'd before the atomic `os.replace`, and the parent directory is fsync'd after (best-effort) so the rename itself is durable.
- **A corrupt `settings.json` is preserved, not silently overwritten.** `_load_or_seed` caught any parse error and immediately reseeded from env defaults, destroying the admin password hash, webhook secret, and autofix allowlist with no backup - so a truncated file from the bug above turned into a full config wipe and admin lockout on the next boot. The unreadable file is now moved aside to a numbered `settings.json.corrupt.N` sidecar (numbered so a bad file reappearing boot-after-boot never clobbers an earlier rescue copy) and logged at ERROR before reseeding. A genuinely missing file is still treated as a normal fresh install and seeds silently.

## [0.11.19] - 2026-06-12

Post-autofix resolve chain fixes: it was broken end to end.

### Fixed
- **The poller's "Did this resolve the problem?" buttons now work.** The auto-fix completion and timeout DMs were the one remaining keyboard sender that never called `record_btn` (the v0.11.18 bug class), so the button gate rejected every tap with the stale-menu toast for exactly the users who get autofix DMs - the resolve follow-up flow was unreachable in normal operation. Both sends are now recorded for the receiving user.
- **Autofix DMs no longer vanish on titles with Markdown metacharacters.** The poller built its DMs with legacy `parse_mode="Markdown"` and raw media titles; a title with an unbalanced `*`/`_`/`[` (e.g. M\*A\*S\*H) made Telegram reject the whole message, the error was swallowed, and the fix was marked complete anyway - the user was never notified. The poller now uses HTML with `html.escape`, matching the webhook handlers.
- **Status is marked before notifying.** Previously a failed `mark_autofix_status` write after a successful completion/timeout DM left the row pending, re-sending the same DM every 60s tick until the write succeeded. The poller now writes the status first and prefers losing one notification over spamming (same policy as the webhook dedupe).
- **Unlinked users can no longer act with the admin API key.** `resolve_start`/`resolve_comment` (the Yes/No buttons on autofix DMs) and `tk_back` fell through to `as_plex_token=None` - the bare admin-key client - when the tapping user had no usable Plex token, closing/commenting/fetching with admin attribution. All three now apply the same gate as the rest of tickets.py: decrypt-failed users are told to re-link, unlinked users to /link first. The identity is re-checked at comment submit time too, in case the link vanished mid-conversation.
- **The resolve conversation now times out (10 min) like every other flow.** It was the only ConversationHandler without `conversation_timeout`, so an abandoned "add a comment" prompt swallowed the user's next plain-text DM - days later - as a comment on the stale issue. Timeout handler clears `awaiting_comment_for`; the key is also covered by `on_error`'s half-state cleanup now.
- **Admin Fix DMs no longer render a dangling "Original issue:" label.** The admin /tickets fix path enqueued pending autofixes with `issue_url=""` (the user /issue path sets the real URL); it now builds the URL from Seerr's public URL, and the poller omits the line entirely for legacy empty-URL rows. The autofix analytics event is also logged for ok/partial results whose search step failed, matching the user path.

## [0.11.18] - 2026-06-11

### Fixed
- **/issue and /link menus no longer die with the "Use the most recent message" toast.** The global button gate (v0.11.6) only admits callbacks from a user's last 3 *recorded* button messages, but only ticket and webhook messages were ever recorded - the `/issue` and `/link` flows never registered their inline keyboards. The gate is fail-open while a user's history is empty, so this stayed hidden until a user received their first webhook ticket DM; from then on every tap on a flow menu (even a freshly sent one) was rejected as stale and the flow stalled. Every button-bearing send/edit in `bot/issue_flow.py` and `bot/link_flow.py` now calls `record_btn`.
- `record_btn` now dedupes: re-recording an already-tracked message (a flow step editing its menu in place) refreshes its timestamp and moves it to the newest history slot instead of appending a duplicate, so a multi-step flow can't evict itself out of its own 3-slot history. It also ignores non-Message returns (the bare `True` an inline-message edit yields) instead of crashing.

## [0.11.17] - 2026-06-08

### Fixed
- **A new command now abandons any in-progress flow ("most recent command wins").** Previously a half-finished `/issue` left its conversation armed in the title/description text state; if the user then started a ticket reply and typed it, the parked `/issue` (registered first) intercepted the text and ran a Seerr search on it, so the user saw `No matches for "<their reply>"` and the reply never reached the ticket. New group=-2 `reset_stale_flows` gate ends every in-progress conversation (issue / ticket / link / resolve) the moment a top-level command arrives, before any following text is processed, so nothing the user types gets swallowed. `/cancel` is exempt so each conversation's own cancel fallback still fires. Mirrors the existing button gate's "newest wins" behavior.

## [0.11.16] - 2026-06-05

### Changed
- **Admin UI copy + layout polish** (no behavior changes):
  - Auto-fix tab: "Allow all linked users" → **"Allow all users"**; allowlist note reworded to `… "Allow all" lets every signed-in user auto-fix.`; daily-limit note reworded to `… "Unlimited" removes the cap for all users.`; tab heading "Auto-fix (Radarr / Sonarr)" → **"Auto-fix"**.
  - A divider now separates each tab's **Test / Save** action row from the fields above it (Telegram, Seerr, Auto-fix, Webhook). On the Webhook tab this also separates Test/Save from the Show / Generate / Copy secret controls.
  - Account tab: dropped "(PBKDF2 + AES-GCM)" from the backup note; restore note shortened to "Overwrites settings, mappings DB, and encryption key after validating. A backup is created before restoring." (the pre-restore snapshot + container restart behavior is unchanged).

## [0.11.15] - 2026-06-05

### Added
- **Auto-fix tab: "Allow all linked users" toggle.** A checkbox above the allowlist input. When checked, every linked user may auto-fix (the admin is always allowed); when unchecked, the existing allowlist applies. New setting `autofix_allow_all` (default `false`); enforcement in `bot/issue_flow.py` is now `allow_all OR tg_id in allowlist`.
- **Auto-fix tab: "Unlimited" toggle for the per-user daily limit.** A checkbox above the limit input. When checked, the per-user daily cap is not enforced and the offer message drops the "remaining today" line. New setting `daily_autofix_unlimited` (default `false`).
- Both toggles render their paired input **readonly + dimmed** while checked (not `disabled`), so the underlying allowlist / number still posts and is **retained** in `settings.json`; un-checking later restores exactly what was entered. Live toggle via a small `bindLock` helper in the page script.

## [0.11.14] - 2026-06-03

### Fixed
- **A test fixture with a hardcoded timeout date.** Once that date passed, the test failed in CI and blocked the v0.11.13 image from publishing, so Docker Hub stayed at v0.11.12. The fixtures now use timestamps relative to the current time, and the overlap test waits on an explicit event instead of a sleep. No source-code changes; this release carries all of v0.11.13's features to Docker Hub.

## [0.11.13] - 2026-06-03

### Added
- **Connection-test buttons on the Telegram, Seerr, Auto-fix, and Webhook tabs.** Each sits to the left of Save. Clicking POSTs the form's values to a new JSON endpoint (`/admin/test/<which>`), then overlays the button: green **PASS ✓** or red **FAIL ✗**, with a one-line detail (bot username / service version / error) beside it. The overlay fades out after 5 seconds and the button returns to neutral.
  - Telegram: validates the typed token against `getMe`.
  - Seerr: pings with the typed URL + API key.
  - Auto-fix: pings whichever of Radarr/Sonarr have a URL filled; PASS only if every configured client succeeds (per-service detail).
  - Webhook: self-POSTs a synthetic `TEST_NOTIFICATION` to the live webhook URL using the **saved** secret, confirming the receiver is reachable and the secret round-trips (so the flow is Generate → Save → Test).
- **Webhook Secret Show / Generate / Copy controls.** The secret is mandatory and auto-generated (it's the value you copy into Seerr's `Authorization Header`), but it was rendered as an unreadable masked field. **Show** toggles reveal/mask, **Generate** rolls a fresh `token_urlsafe`-shaped value and reveals it, **Copy** puts it on the clipboard (with an `execCommand` fallback).

### Fixed
- **`autocomplete="off"` on all config-secret fields** (Telegram token, Seerr/Radarr/Sonarr API keys, Webhook secret). Stops the browser password manager from silently overwriting these `type="password"` fields with the saved admin login password, which could have clobbered the working secret on the next Save.

## [0.11.12] - 2026-05-30

### Notes
- Internal test tooling only; no source-code logic changes.

## [0.11.11] - 2026-05-30

### Security
- **PBKDF2 auto-upgrade on successful login**. After a successful `verify_password`, the stored hash's iteration count is parsed from the `pbkdf2_sha256$<iters>$<salt>$<hash>` format and compared against the current `PBKDF2_ITERATIONS`. If lower, the password is rehashed and persisted, and an `event=password_rehashed user=... ip=... from_iters=N to_iters=M` audit line is written. The rehash is wrapped in its own try/except so a write failure doesn't roll back the (already-successful) login.

### Removed
- **`_run_autofix` and `_run_mark_failed` back-compat shims** in `bot/tickets.py`. Confirmed orphan since v0.11.7 migrated `bot/issue_flow.py` to call `_run_arr_action` directly. Module docstring updated to drop them from the public-entry-points list.
- **Unused-imports sweep across `bot/*` and root modules.** `bot/app.py` (`typing.Optional`), `bot/shared.py` (`html`), `bot/link_flow.py` (`_record_btn`), `bot/resolve_flow.py` (`typing.Optional`, `InlineKeyboardButton`, `InlineKeyboardMarkup`, `_token_for`), `bot/tickets.py` (`AUTOFIX_ELIGIBLE_TYPES`), `webui.py` (`CSRF_COOKIE`). Pyflakes-clean now.

## [0.11.10] - 2026-05-30

### Fixed
- **Autofix poller no longer double-notifies on overlapping ticks**. New module-level `_inflight: set[int]` in `bot/autofix_poll.py` tracks fix IDs currently being processed; the next tick skips any ID still in flight. Fixes the "Sonarr is slow → tick stretches past 60s → next tick fires `_notify_complete` again before `mark_autofix_status('complete')` lands" failure mode.
- **`/issue` search results carry a version tag**. Every fresh `_show_search_results` bumps `ctx.user_data["search_version"]` and embeds it in each result's `callback_data` (now `media:<version>:<media_type>:<tmdb_id>`). `issue_pick_media` verifies the version matches before resolving, so rapid `/issue → A → /issue → B` reentry no longer causes the in-flight pick to pull the wrong item from the freshly-replaced `search_results` dict. The mismatching tap gets a clean "Search context changed (you started a new /issue search since this keyboard appeared). /issue to pick again." message.

### Changed
- **`SeerrClient._as_user` caches authenticated user clients per Plex token**. LRU + TTL (`_USER_CLIENT_MAX=32`, `_USER_CLIENT_TTL_S=300`). Under a webhook comment flood, repeated `add_issue_comment` / `resolve_issue` / `list_issues` / `create_issue` / `get_issue` calls as the same Plex user no longer pay the TCP-handshake + `/auth/plex` cost on every invocation. The cache owns each client's lifecycle; the per-call `try: ... finally: await client.aclose()` blocks in five caller sites have been removed. `SeerrClient.close()` drains the cache (closes every cached client) on shutdown.

### Notes
- Callback_data format change: old `media:movie:42` is now `media:1:movie:42`. Any keyboard rendered by a pre-0.11.10 process whose pick lands after the upgrade will fall through to "Couldn't parse selection. /issue to start over." That's the correct behavior, since those keyboards' search_results dicts don't survive the restart either.

## [0.11.9] - 2026-05-30

### Changed
- **`_apply_fix` decomposed** into `_resolve_fix_context` + `_enqueue_fix_completion` + a thin policy core. New `_FixContext` dataclass carries the resolved issue + media + label between the helpers.
- **`format_media_label(title, year, *, season, episode)` shared helper** replaces four sites that each rendered this independently: `cmd_tickets`, `_build_ticket_detail`, `_apply_fix`, `_submit_issue`. The display format is now uniform: `Title (Year) - S01E08`. (`/tickets` list previously rendered `Title (Year) S01E08` without the dash, a minor cosmetic shift.)
- **`PendingAutofix.is_complete(radarr, sonarr) -> tuple[bool, str]` method**. The poller's inline movie-vs-episode-vs-season branching moves into the data type. Returns `(done, extra)` where `extra` is the `(present/total episodes)` suffix used by `_notify_complete`.
- **Non-admin `/start` cleaned up.** Greeting + commands only, no connection diagnostics, no inline `/link` directive. Admin path keeps diagnostics.
- **Startup admin DM now includes the version string** (`"👋 Bot is online (v0.11.9)."`).
- **`_post_init` startup-DM failures classified**: distinct WARN per cause: "bot was blocked", "chat not found" (with the "must be a numeric ID from @userinfobot" hint), "user is deactivated", instead of a catch-all "likely never started a conversation."

### Fixed
- **`cmd_link_didnt_work` clears `link_active_loop` explicitly on timeout and success** so the conversation frees up immediately instead of waiting for the 30-min `_link_conversation` timeout.
- **`format_age` logs WARN once per unparseable timestamp prefix** instead of silently returning `"?"`. New module-level `_FORMAT_AGE_WARNED` set; first hit for each 20-char prefix surfaces, repeats are quiet.
- **Webhook 401 logging sampled per IP**. First rejection from each IP logs at WARN; further rejections from the same IP within 5 minutes drop to DEBUG. Botnet probing no longer floods the operational log.
- **Admin-only callback gate factored into `_require_admin(q, ctx, *, action_label)`**. `tk_close_menu`, `tk_close_direct`, `tk_close_with_comment_start`, `tk_fix`, `_apply_fix` migrated. Non-admin taps now get an "Admin only." toast and an `admin_callback_blocked` audit log entry (was: silent no-op).
- **`on_error` clears known conversation `user_data` keys**. New `_CONVERSATION_USER_DATA_KEYS` tuple covers `tk_reply_id`, `tk_close_after`, `link_active_loop`, `media`, `search_results`, `seasons`, `season`, `episode`, `issue_type`, `description`, `autofix`, `research_parent`. A mid-conversation crash no longer leaks half-state into the next conversation.

## [0.11.8] - 2026-05-30

### Fixed
- **`load_or_create_session_secret` no longer strips bytes from the loaded secret.** The previous `p.read_bytes().strip()` call removed ASCII whitespace bytes (`\n`, `\t`, ` `, etc.) from both ends of the 32-byte random secret. Since `secrets.token_bytes(32)` returns uniformly random bytes, ~7% of secrets had a whitespace byte at one end; on those installs the runtime session key was 30 or 31 bytes (silently truncated) and varied between the first and second load. CI on v0.11.7 caught the case where a freshly-generated secret happened to start with `\n` and the round-trip mismatch failed `test_session_secret_persists`.
### Notes
- **Back-compat hazard for the ~7% of installs whose existing session secret has a leading or trailing whitespace byte on disk.** The pre-v0.11.8 binary read that secret minus those bytes; the v0.11.8 binary will read the full 32 bytes. The HMAC key changes → previously-issued admin session cookies become invalid → admin sees one auto-logout on the upgrade. Re-login is the only step.

## [0.11.7] - 2026-05-29

### Fixed
- **`_submit_issue` was calling `_run_autofix` with a stale tuple-unpacking shape.** Carried over from before v0.11.3 made the orchestrators return `FixResult`; would have `ValueError`'d on first user-side auto-fix-during-/issue. Rewritten to consume the structured result + use `result.should_poll` to decide whether to enqueue the completion poller.

### Added
- **`const.py`**: named timeouts and limits used across multiple modules: Plex poll cadence + window + escalation threshold + backoff cap, autofix poll interval / first-delay / 6h timeout, keyboard layout caps (3/row), search result count, HTTP upload caps (32MB admin restore vs 128KB webhook), and the three ConversationHandler timeouts. Single source of truth for tuning.
- **`bot/callback_prefixes.py`**: named constants for every `callback_data` prefix (`TK_OPEN`, `TK_REPLY`, `TK_FIX_REDOWNLOAD`, `TK_FIX_MARK_FAILED`, `TK_CLOSE`, `TK_CLOSE_WITH_COMMENT`, `TK_CLOSE_DIRECT`, `TK_BACK`, `LINK_CONSENT`, `LINK_PLATFORM`, `LINK_HELP`, `ISSUE_MEDIA`, `ISSUE_SEASON`, `ISSUE_EPISODE`, `ISSUE_TYPE`, `ISSUE_AUTOFIX_OFFER`, `ISSUE_AUTOFIX_CONFIRM`, `ISSUE_CANCEL`, `ISSUE_RESEARCH_PARENT`, `RESOLVE`). All inline keyboards and `CallbackQueryHandler` patterns updated to use them.

### Changed
- **`_run_autofix` and `_run_mark_failed` collapse into `_run_arr_action`** (`bot/tickets.py`) keyed by `action: Literal["fix", "mark_failed"]`. The two outer names remain as one-line back-compat shims; `_apply_fix` and `_submit_issue` are migrated to call `_run_arr_action` directly.
- **`bot/app.py`, `bot/link_flow.py`, `bot/issue_flow.py`, `bot/autofix_poll.py`, `bot/tickets.py`, `bot/resolve_flow.py`, `bot/webhook_handlers.py`, `bot/shared.py`** all import named constants instead of carrying magic strings + magic numbers (Plex poll iters, autofix poll interval, conversation timeouts, keyboard buttons-per-row, search result count, upload caps).
- **Module-level docstrings on `bot/*.py`** refined for the v0.11.5 split's responsibility lines.

### Removed
- **`tk_reply_menu` callback handler + the `tkrmenu:` pattern registration.** Confirmed orphan (no keyboard emits `tkrmenu:` since v0.10.4 made admin Reply go direct).

### Updated
- `Dockerfile`: `const.py` added to the top-level `COPY` list.

### Notes
- Mostly internal tidying, plus one user path that had been quietly broken since v0.11.3 put right.

## [0.11.6] - 2026-05-28

### Fixed
- **Allowlist read-then-await race**. `bot/issue_flow.py issue_description` now snapshots `bot_data["allowlist"]` into a `frozenset` at handler entry, so a mid-handler settings reload can't shift the eligibility check to a stale set during the subsequent `count_autofix_24h` await.
- **`btn_msgs` gate is now race-tolerant**. The gate tracks the last 3 button-bearing messages per user (was: only the latest); rapid-fire webhook DMs no longer make each-other's buttons look stale. Read of the per-user list happens once at gate entry, so there is no read-then-await window. Eviction is FIFO at `BTN_HISTORY_MAX=3`.
- **Autofix poller re-fetches arr clients per iteration**. `bot/autofix_poll.py poll_pending_autofixes` reads `radarr`/`sonarr` from `bot_data` inside the per-fix loop, so a settings reload during a 10-fix tick picks up the new clients on the very next iteration. The earlier "capture-once-per-tick" pattern could close-then-touch a captured client mid-loop.
- **`_close_old` tasks are tracked and drained on shutdown**. `bot/app.py _build_clients_from_settings` parks a strong reference to each settings-reload close task in `bot_data["_pending_closes"]`; `_post_shutdown` awaits them via `asyncio.gather` before closing current clients. Eliminates "Task was destroyed while it is pending!" warnings on hot reload + shutdown.
- **`_post_shutdown` now closes Seerr/Radarr/Sonarr/Plex clients explicitly.** Previous shutdown leaked httpx connection pools.
- **`tk_reply_text` post-await mismatch check**. After `seerr.add_issue_comment` returns, the handler verifies `ctx.user_data["tk_reply_id"]` still matches the `issue_id` bound at entry. If the user kicked off a new reply flow during the await, the comment still landed on the right ticket (the binding is local) but the close-after side effect is suppressed, with an honest "reply posted; you've started a new one since then" message.

### Added
- **`conversation_timeout` on all three ConversationHandlers.** `_ticket_conversation` and `_issue_conversation` get 600s (10 min); `_link_conversation` gets 1800s (30 min, covering the 28-min strong-PIN window). Each defines a `ConversationHandler.TIMEOUT` state handler that clears the relevant `user_data` keys (`tk_reply_id`/`tk_close_after`, `link_active_loop`, or the issue flow's `media`/`search_results`/`seasons`/`season`/`episode`/`issue_type`/`description`/`autofix`). Abandoned conversations no longer leak state for the life of the process.

### Notes
- Also picked up several stale-imports + missing-imports inside the split modules that pyflakes flagged (`secrets` in `link_flow`, `asyncio` in `tickets`, `UserStore` in `resolve_flow`, `_require_seerr` in `link_flow` and `issue_flow`, `CreatedIssue` in `issue_flow`, and a duplicate local `_ticket_detail_kb` that shadowed the shared one). None affected the import chain (function bodies aren't evaluated at module load) but they would have NameError'd the first time those handlers ran. All fixed.

## [0.11.5] - 2026-05-28

### Changed
- **`bot.py` split into a `bot/` package** along domain lines. ~2560 lines now spread across nine modules: `bot/app.py` (wiring, `main()`, startup/shutdown, `_check_connections`, `cmd_start`/`cmd_status`, error handler, setup-only path), `bot/shared.py` (constants, conversation states, cross-module helpers, `format_media_title_line`), `bot/webhook_handlers.py`, `bot/tickets.py`, `bot/issue_flow.py`, `bot/link_flow.py`, `bot/autofix_poll.py`, `bot/resolve_flow.py`, plus `bot/__init__.py` and `bot/__main__.py`. Entry point is now `python -m bot`. No behavior changes; pure refactor.
- **Per-client three-step workflow helpers.** `sonarr._run_episode_workflow(*, series, match, blocklist: bool)` and `radarr._run_movie_workflow(*, movie, blocklist: bool)` collapse the near-identical orchestration that previously lived inside `auto_fix*` / `mark_failed*`. Both pairs of public methods drop from ~60 lines each to a ~5-line prelude + delegation. Same `FixResult` semantics as v0.11.3.
- **`_check_connections` uses `ping()` instead of reaching into `_client`.** Adds `ping()` to `SeerrClient`, `RadarrClient`, `SonarrClient` (each calls the upstream version endpoint via the standard `execute()` wrapper, so retries + classified errors come along for free).

### Added
- **`format_media_title_line(seerr, media, *, problem_season=None, problem_episode=None)`** in `bot/shared.py`. Builds `"🎬 Movie Title (Year)"` or `"📺 Show Title (Year) - S01E02"` from a Seerr webhook payload's media block. Used by all three `handle_seerr_*` handlers; deletes ~40 lines of drifting title-construction code.
- **`format_se_suffix(problem_season, problem_episode)`** helper used by the new title formatter and the `reported` flow's season/episode suffix.

### Removed
- `SeerrClient.find_user` + the `SeerrUser` dataclass: dead code, never called from the bot.
- `bot.py`: replaced by the `bot/` package. `python bot.py` → `python -m bot`.

### Updated
- `Dockerfile`: `COPY bot/ ./bot/` plus the unchanged top-level modules; `CMD ["python", "-m", "bot"]`.

### Notes
- `bot/shared.py` exposes both the new clean names (`format_age`, `token_for`, `record_btn`, etc.) and underscore-prefixed aliases (`_format_age`, `_token_for`, `_record_btn`, etc.) so the extracted handler modules keep their original symbol references without renaming. New call sites should prefer the unprefixed names.
- Large refactor with no intended behavior change.

## [0.11.4] - 2026-05-28

### Security
- **CSRF tokens on every admin POST.** Double-submit cookie pattern: a `usher_csrf` cookie (SameSite=Strict) is set on every form-rendering page; every POST validates the cookie matches a hidden `csrf_token` form field via `hmac.compare_digest`. Pre-auth flows (`/admin/setup`, `/admin/login`) and authenticated flows (`/admin/*`) both gated. Validation lives in `auth_util.validate_csrf`.
- **Login throttling.** 5 failed login attempts per IP within a 5-minute sliding window returns HTTP 429 with `Retry-After`; success resets the counter. `auth_util.LoginThrottle` is process-local in-memory.
- **First-run setup token.** On a fresh install (no admin account, no `/data/setup_token` file), `auth_util.load_or_create_setup_token` generates a random token, persists it to `/data/setup_token` (chmod 600), and logs it at WARNING level. `/admin/setup` rejects submissions without a matching token, so the first visitor on a LAN-exposed port can't claim the admin account silently. Token is cleared on successful setup. Existing installs (admin already configured) skip the token check entirely.
- **Audit log.** Dedicated `usher.audit` logger records `login_success`, `login_fail`, `login_throttled`, `login_csrf_fail`, `setup_csrf_fail`, `setup_token_fail`, `setup_complete`, `password_changed`, `backup_download`, `restore_complete`, `admin_csrf_fail`, `logout` with `user`, `ip`, and event-specific fields. Searchable with `grep usher.audit`.
- **`Secure` cookie flag when behind HTTPS.** Session and CSRF cookies set `Secure=True` when `request.scheme == "https"` or `X-Forwarded-Proto: https` is present. Plain-HTTP LAN installs keep working unchanged.
- **Backup ZIP can be wrapped with a passphrase.** New `backup_crypto.py`: PBKDF2(SHA-256, 600k iters) over the passphrase → 32-byte key → Fernet (AES-128-CBC + HMAC-SHA256). Output format: 11-byte magic `USHER-BAK1\n` + 16-byte salt + Fernet token. File extension changes to `.usher-backup`. Restore detects the format by magic prefix and prompts for the passphrase. The Account tab adds an optional "Passphrase" field to both backup and restore forms.
- **`restore_upload` validates uploads before overwriting.** Each member of the uploaded ZIP is sanity-checked: `settings.json` must parse and accept into the `Settings` dataclass; `encryption.key` must initialize a `Fernet(key)` without raising; `mappings.sqlite` is written to a tempfile and validated with `PRAGMA integrity_check` (must return `ok`). Current `settings.json`, `mappings.sqlite`, and `encryption.key` are copied to `/data/pre-restore-YYYYMMDD-HHMMSS/` before the new files land.

### Changed
- **Clean shutdown instead of `os._exit(0)`.** Settings-change-triggered restarts (`bot.py` setup-only mode + full-mode `_on_settings_changed`) and the post-restore exit in `webui.py` now send `SIGTERM` to self after a 2s delay via `_schedule_clean_exit`, letting PTB's `run_polling` and aiohttp's `runner.cleanup()` close httpx clients, DB connections, and the HTTP server gracefully. Falls back to `os._exit(0)` only if `SIGTERM` dispatch itself fails.
- **`/admin/backup` is now a POST.** Previous GET still worked but couldn't accept the optional passphrase. CSRF token required. Plain (no passphrase) downloads still serve a `.zip`.

### Added
- **`auth_util.py`**: `LoginThrottle`, CSRF helpers (`validate_csrf`, `attach_csrf_cookie`, `generate_csrf_token`, `csrf_for_request`), setup-token persistence (`load_or_create_setup_token`, `clear_setup_token`), `request_is_secure`, `client_ip`, `audit`.
- **`backup_crypto.py`**: `wrap`, `unwrap`, `is_wrapped`, format constants.

### Notes
- Existing installs upgrading from <0.11.4 keep working: the setup-token guard only fires when `admin.is_set()` is False, and existing CSRF cookies are minted on the next GET. No data migration required.

## [0.11.3] - 2026-05-28

### Added
- **`http_util.py`**: shared `APIError` hierarchy (`TransientAPIError`, `PermanentAPIError`, `NotFoundAPIError`), error-body parser (extracts Seerr/Arr `{"message": "..."}` so user-facing text carries the real reason), `execute()` wrapper that handles retry + classify in one call, and `user_friendly_message(exc)` that formats exceptions for Telegram without leaking URLs/headers/stack traces.
- **`fix_result.py`**: `FixResult` dataclass with `status` (`ok`/`partial`/`failed`), `message`, `steps_done`, and `poll_info`. `.should_poll` is True iff a fresh search was triggered, so partial successes still enqueue the autofix poller.
- **Transient-failure retry across all API clients.** Seerr / Sonarr / Radarr / Plex calls now retry 429 + 502/503/504/408, plus `httpx.ConnectError`, `TimeoutException`, and `RemoteProtocolError`, up to 3 times with capped exponential backoff (0.5s → 5s cap, jittered). 4xx (except retryable) raises immediately as `PermanentAPIError`; 404 surfaces as `NotFoundAPIError`.
- **Autofix poller distinguishes media-gone from transient.** `NotFoundAPIError` on the `has_file` poll marks the pending row `failed` and DMs the user that the media was removed instead of polling for the full 6h timeout. `TransientAPIError` keeps polling next tick.
- **Plex pin-poll escalation.** Per-poll backoff goes 3s → 6s → 12s on consecutive failures; after 5 in a row the user gets a one-time "⚠️ Plex's API isn't responding right now" DM so they don't think the bot is silently broken.
- **Telegram BadRequest fallback** via new `_edit_or_send(q, text, **kwargs)` helper. When `edit_message_text` fails because the admin edited or deleted the source message, a new `send_message` lands in the same chat instead of silently swallowing the response.

### Changed
- **Mark Failed / Auto Fix return `FixResult`.** `sonarr.mark_failed_episode`, `sonarr.auto_fix_episode`, `sonarr.auto_fix_season`, `radarr.mark_failed`, `radarr.auto_fix`, plus `_run_autofix` / `_run_mark_failed` all use the structured result. `_apply_fix` consumes `result.should_poll` and `result.status` to deliver honest partial-success messages while still enqueueing the poller when search succeeded.
- **All user-facing exception strings sanitized.** ~14 sites in `bot.py` (cmd_tickets, tk_*, _finalize_link, _submit_issue, _check_connections, cmd_link*, etc.) now route via `user_friendly_message()` so users see "Seerr isn't responding right now; try again in a minute." instead of `Client error '503 Service Unavailable' for url 'http://192.168.x.x...'`. Logs still get the full exception via `logger.exception`.

## [0.11.2] - 2026-05-28

### Added
- **pytest harness.** New `tests/` directory with coverage of `Settings` round-trips and `SettingsStore` upgrade paths (`test_settings.py`); `UserStore` lifecycle including decrypt-failed semantics across key rotation and concurrent-write smoke (`test_store.py`); webhook auth + dispatch + dedupe + size cap + handler-exception containment (`test_webhook.py`); pure helpers `_format_age` and `_derive_parent_name` (`test_helpers.py`).
- **Dev dependencies file** (`requirements-dev.txt`): pytest + pytest-asyncio. Not pulled into the Docker image.
- **`pytest.ini`** sets `asyncio_mode = auto` so async tests don't need a per-function decorator.
- **CI test workflow** (`.github/workflows/test.yml`) runs on every push to main and on PRs.
- **Release workflow now gates on tests.** The build job depends on a test job; tag pushes won't ship an image if tests fail.

### Notes
- No source-code logic changes; this is purely a CI safety net ahead of the heavier refactors in v0.11.5 (bot.py split) and v0.11.6 (concurrency hardening).
- The `_format_age` and `_derive_parent_name` tests import `bot.py` directly. `bot.py` has no side effects at module level beyond imports + class/function defs, so this is safe in CI without env vars set.

## [0.11.1] - 2026-05-28

### Changed
- **All `UserStore` methods are now async.** SQLite work moves into `asyncio.to_thread` so a slow DB call no longer blocks the event loop (other coroutines like the Plex `/link` poll, webhook handlers, and autofix poller can now interleave with DB activity). All ~25 call sites in `bot.py` updated with `await`.
- **`_token_for` is now async and returns a tri-state `(is_admin, token, decrypt_failed)`.** Callers can distinguish "not linked" from "linked but token won't decrypt" and surface the right message.

### Added
- **WAL journal mode and `busy_timeout=5000`.** The SQLite connection helper opens with a 5-second busy timeout, and the schema-init step enables WAL once per database file. Combined, these eliminate `database is locked` exceptions under realistic concurrent load (webhook flood + autofix poll + in-flight `/link` poll).
- **Locked-DB retry with backoff.** `UserStore._run_sync_with_retry` retries `OperationalError("...locked...")` up to 5 times with exponential backoff (50ms → 800ms; worst-case total ~1.5s) before re-raising. Lives off the event loop so the sleeps don't stall anything else.
- **`Mapping.plex_token_decrypt_failed: bool`.** Distinguishes a token row that exists but can't be decrypted (likely key rotation) from a row that has no token (legacy or never linked with Plex).
- **`UserStore.count_decrypt_failures()`.** Used at startup to count mappings whose tokens won't decrypt with the current key. If the count is non-zero, admin gets a one-time DM at startup with the count and a pointer to investigate.
- **User-visible "link broken" message.** When a callsite needs a user's Plex token and finds the row exists but decrypt failed, the user is told to `/unlink` and re-run `/link` instead of being silently treated as unlinked.

### Removed
- `TokenCrypto.safe_decrypt`: its tri-state logic moved into `UserStore._decrypt_field` so `Mapping` construction can populate `plex_token_decrypt_failed` cleanly.

### Notes
- WAL mode persists across connections, so the one-time `PRAGMA journal_mode = WAL` at schema init is enough; existing databases will be migrated to WAL automatically the next time `_init_schema` runs.

## [0.11.0] - 2026-05-28

### Security
- **Webhook secret comparison is now constant-time.** `webhook.py` switched from `auth != secret` to `hmac.compare_digest(...)` to eliminate the timing side-channel that could let a LAN-resident attacker recover the secret byte by byte.
- **Webhook secret is now mandatory.** Previously empty was silently allowed, which made the receiver accept any POST. `SettingsStore` auto-generates a secret on first load if none is present (a warning is logged with a pointer to the `/admin` Webhook tab where the value can be read and pasted into Seerr's webhook config). The webhook handler refuses all POSTs when the secret is somehow unset (defense in depth). The webui rejects an empty secret on save.

### Added
- **Webhook body size cap (128KB).** The parent aiohttp app keeps its 32MB ceiling for admin backup restores; the webhook handler now enforces a 128KB ceiling via Content-Length check + read-time check, so unauthenticated clients can't force 32MB allocations per request.
- **Webhook deduplication.** A 60-second / 256-entry bounded SHA-256 body-hash cache drops duplicate deliveries (e.g., Seerr retries after a transient blip). The dedupe cache lives in the handler closure and evicts on TTL + size.
- **`usher_public_url` scheme validation.** The webui's Telegram tab now rejects URLs that don't start with `http://` or `https://`. Empty is still acceptable (means "not configured"). New `settings.validate_public_url(url)` helper.

### Fixed
- **Webhook handlers no longer return 500 on internal exceptions.** Previously a transient Telegram 429 or DB lock inside `handle_seerr_*` returned 500, Seerr retried on backoff, and once throttling cleared the admin got duplicate DMs for the same event. Now: log the exception, return 200. We'd rather lose one notification than spam the admin with five.

## [0.10.6] - 2026-05-28

### Fixed
- **"Mark Failed" now actually replaces the file.** Previous behavior only called Sonarr/Radarr's `/history/failed/{id}` endpoint, which blocklists the release but does NOT delete the on-disk file or trigger a new search unless the global "Redownload Failed" setting is on (it usually isn't). Symptom: instant "marked failed" confirmation, but the broken file stayed on disk and SABnzbd never saw a new job.

  `mark_failed_episode` (Sonarr) and `mark_failed` (Radarr) now perform a strict superset of `auto_fix` / `auto_fix_episode`:
  1. Blocklist the most recent grab via `/history/failed/{id}` (skipped cleanly if no grab history exists).
  2. Delete the on-disk file (if present).
  3. Trigger a fresh search.

  Success message updated to reflect the actual end-state. `poll_info` shape unchanged, so the existing post-fix polling in `_run_mark_failed` continues to work without modification.

### Notes
- Cause found on a TV episode: the file was a 1.1 GB zero-byte payload (EBML header all `0x00`) that Plex's `/transcode/universal/decision` endpoint rejected with HTTP 400. "Mark Failed" was the right user intent but didn't carry out the file replacement.

## [0.10.5] - 2026-05-28

### Added
- **Ticket detail now includes the original report text.** `IssueListItem` gains a `description` field; `SeerrClient.get_issue` populates it from the first entry in the issue's `comments` array (Seerr stores the original description there at creation time). The `/tickets` drilldown now appends:
  ```
  Description:
  "subtitles are out of sync"
  ```
  under the metadata block.

### Changed
- Close sub-menu button labels trimmed: `[💬 With comment]` → `[💬 Comment]`, `[✓ Without comment]` → `[✓ No comment]`. Cancel unchanged.

## [0.10.4] - 2026-05-28

### Fixed
- **Reply was silently no-op'ing on the second attempt** after a previous reply conversation was abandoned without sending text or `/cancel`. `_ticket_conversation` was missing `allow_reentry=True`, so the entry-point callback was a no-op while a stale conversation was still considered "active." Added the flag, so re-tapping Reply now re-enters cleanly.

### Added
- **Global "stale button" gate with 6-hour expiry.** A `TypeHandler` registered at group `-1` runs before any callback handler. It tracks the most recent button-bearing bot message per user (`bot_data["btn_msgs"][user_id]`) and dismisses callbacks from older messages or messages older than 6 hours with an explanatory toast + strips the buttons. Prevents stale buttons in chat history from misfiring. Six-hour TTL matches the auto-fix completion timeout.
- **`[⬅️ Cancel]` button on the Close and Fix sub-menus.** Tapping returns to the ticket detail view (edits the message back via the new `tk_back` handler) so admin can back out without committing to either action.
- Removed the `[✅ Close]` shortcut from the Fix sub-menu; Close belongs only under the dedicated Close path.

### Changed
- **Admin top-level `[💬 Reply]` now goes straight to the reply input** (no `[Reply] [Close]` sub-menu). Only `[Close]` and `[🔧 Fix]` keep their sub-menus (since each has multiple action variants). Affects both the `/tickets` detail and the new-issue admin DM. The `tk_reply_menu` handler is retained for backward compatibility with any old buttons still floating in chat history, but no new buttons route to it.
- **Ticket detail message now shows full context.** Tapping `[#N]` from `/tickets` previously opened a bare `Ticket #N: choose an action` line. Now `tk_open` fetches the issue via `SeerrClient.get_issue()` and renders:
  ```
  Ticket #12
  📺 Example Show (2026) - S01E08
  Issue: 🎥 Video
  Reported by: alice
  Age: 7h ago
  ```
  Same buttons attached. Refactored into a `_build_ticket_detail` helper shared with `tk_back`.

### Notes
- Button tracking applies to `/tickets`-flow messages (list, detail, sub-menus) and webhook DMs (new-issue admin, comment-reply). `/issue` and `/link` flows aren't yet tracked; those are bounded conversations that self-clean on completion or timeout, so staleness is less of a concern. Easy to extend later.

### Changed
- Usher version now reported in the "Bot is online" status block as a regular bullet alongside Seerr/Radarr/Sonarr (e.g. `• Usher: ✅ 0.10.3`) instead of being prefixed to the header line. Consistent style with the other services.

## [0.10.2] - 2026-05-27

### Changed
- **Search-result buttons switched from title-as-label to keycap emoji buttons** (1️⃣ 2️⃣ 3️⃣ …) laid out 3 per row max. For 5 results this lands as `[1 2 3]` on the top row and `[4 5 Cancel]` on the bottom row (Cancel piggybacks on the last partial row when there's space). Full titles are now in the message body where Telegram can word-wrap them, so no more truncation regardless of title length. The `\n`-in-label trick from v0.10.1 didn't render as line breaks on iOS/Android Telegram clients (only Desktop seemed to honor it), so this is a cleaner path. Removed the now-dead `_format_search_button` helper.

## [0.10.1] - 2026-05-27

### Added
- **Multi-line search-result buttons.** Long media titles no longer get hard-truncated at ~60 chars. A `\n` is inserted near the middle of long labels so Telegram renders the button on two lines, doubling visible width before any truncation kicks in (cap is now 90 chars).
- **Specials (S00) included in the TV season picker** as a "Specials" entry. Anime movies / OVAs / tie-in specials often live there; users were previously locked out of reporting issues on them.
- **Parent-show re-search fallback.** When a search query contains a separator (`:`, ` - `, an em dash, ` | `) AND every Seerr result is out-of-library, the bot offers a `🔍 Search "..." instead` button using the part before the separator. Same button also shows on the "title isn't in your library" error message, so the user can pivot without restarting `/issue`. Refactored `issue_title` and the new `issue_research_parent` callback to share a `_show_search_results` helper.
- **Usher version in the "Bot is online" startup DM.** Header is now `👋 Usher vX.Y.Z is online.`
- **Admin also DM'd on resolved issues.** `handle_seerr_resolved` now sends a notification to the admin (in addition to the reporter) whenever a ticket is resolved, unless the admin IS the reporter. Format: `✅ Issue #N resolved\n<title>\nReported by: <user>`. Filled the gap left when we disabled Seerr's built-in Telegram notification integration in favor of Usher's webhook.

### Fixed
- **New-issue admin DMs were silently dropped.** v0.10.0 looked for `notification_type == "ISSUE_REPORTED"`, but Seerr's webhook payload uses the enum name `ISSUE_CREATED` (the UI label "Issue Reported" is just a display string). The receiver now accepts both spellings. Also bumped the "unhandled notification_type" log from `DEBUG` to `INFO` so future payload-name mismatches surface immediately.

## [0.10.0] - 2026-05-26

### Added
- **Admin DM on new issue.** When a user files a ticket, the admin gets a rich DM with media context, issue type, reporter, status, description, and inline action buttons. Skipped when the admin is the reporter (they already got the `/issue` confirmation).
- **`ISSUE_REPORTED` webhook handler** in the receiver (alongside the existing `ISSUE_COMMENT` and `ISSUE_RESOLVED` dispatches). Requires "Issue Reported" enabled in Seerr → Notifications → Webhook.
- **`SonarrClient.mark_failed_episode` / `RadarrClient.mark_failed`**: call the `*/history/failed/{historyId}` endpoint on the most recent grab record. Radarr/Sonarr handle the blocklist + new-search side effects automatically.
- **`_run_mark_failed`** -- sibling of `_run_autofix`, routes movie vs episode to the right client method.

### Changed
- **Admin ticket detail now has 2-level menus** (matches the Close menu pattern that already existed):
  - Top-level: `[💬 Reply] [🔧 Fix] [✅ Close]`
  - **Reply sub-menu** (admin): `[💬 Reply]` (reply input) / `[✅ Close]` (close without comment, quick out)
  - **Fix sub-menu** (admin): `[🔄 Redownload]` (delete + search, the old auto-fix behavior) / `[🚫 Mark Failed]` (new: Radarr/Sonarr blocklist + re-search) / `[✅ Close]` (quick out)
  - **Close sub-menu** (admin, unchanged): `[💬 With comment]` / `[✓ Without comment]`
  - Users still get a single-tap `[💬 Reply]` that goes straight to input (no sub-menu).
- **Comment notification format** now uses an explicit `From:` line and `Comment:` label with blank-line spacing between sections.
- **Episode formatting is zero-padded everywhere** (`S01E02` instead of `S1E2`) -- /tickets list, /issue confirmation, comment DM, resolved DM, new-issue admin DM, fix-started message.

### Also included
- Whole-season / whole-show auto-fix is refused (episode or movie only).
- `ISSUE_RESOLVED` webhook DMs the reporter when their ticket is closed.

### Notes
- Non-admin auto-fix from the `/issue` flow remains delete + search only; users do not get a `[Mark Failed]` option.
- `sonarr.auto_fix_season` is still defined but unreferenced.

## [0.9.6] - 2026-05-26

### Added
- **Admin `[🔧 Fix]` button on the ticket detail.** Admin ticket actions are now `[💬 Reply] [🔧 Fix] [✅ Close]`. Fix triggers the auto-fix delete-and-research flow on the media the ticket is about (movie via Radarr, TV episode/season via Sonarr), and enqueues a pending-autofix record so the admin gets a DM when the new file finishes downloading.
- `SeerrClient.get_issue(id)` for fetching a single ticket's details (needed to know what media + S/E to fix).

### Changed
- Auth code now renders as plain bold text (e.g. **ABCD**) instead of the emoji-sized squared letters. Added a blank line under the code plus a "Code expires in 15 minutes." line as filler so the code has breathing room above the inline button (Telegram strips trailing blank lines otherwise).
- Removed the now-unused `_emoji_code` helper.

## [0.9.5] - 2026-05-26

### Changed
- Auth code rendering uses Negative Squared Latin Capital Letters (🅐-🅩) for letters instead of Mathematical Bold (𝐀-𝐙). The squared letters render at full emoji size on Telegram and match the keycap digit emojis, so the whole code is visually consistent and actually large.

## [0.9.4] - 2026-05-26

### Fixed
- **Polling loop race when user tapped "Didn't work?" mid-poll.** The cancel-flag pattern in v0.9.3 had a set-true-then-reset-false sequence around the `await request_pin(...)` call. The old poll's sleep could outlast the flag's True state, miss it, then see the reset-to-False, and keep running. Two concurrent polls hit Plex's rate limit (429 Too Many Requests) and probably caused the spurious 400 some testers saw on `request_pin`. Replaced the boolean flag with a per-loop random `loop_id`; new loops claim the slot, old loops bail when their ID no longer matches. No reset, no race.
- **Plex `request_pin` now logs the response body on HTTP errors** so future "400 Bad Request" reports include Plex's actual error message in the log.

### Changed
- **Weak-PIN fallback message redesigned:**
  - Code rendered as big bold characters (Mathematical Bold for letters, keycap emojis for digits), visible from across the room.
  - `disable_web_page_preview=True` so no Plex preview card.
  - Removed "plex.tv/link" from the message body to kill Telegram's auto-linking; the URL only appears in the `[📋 Copy plex.tv/link]` button label. Users tap the button, paste in a browser, then type the short code from memory.

## [0.9.3] - 2026-05-26

### Changed
- **Reworked `/link` into a guided multi-step flow with platform-aware paths and a fail-state fallback.** After consent, the bot asks the user whether they're on Desktop or iOS/Android.
  - **Desktop:** strong-PIN auth URL surfaced as a `[🌐 Open Plex authorization]` button. One tap, opens in their normal browser, sign in + Allow.
  - **iOS/Android:** strong-PIN auth URL exposed as a `[📋 Copy auth link]` button (uses Bot API 8.0's `CopyTextButton`). User pastes it into a real browser to avoid Telegram's in-app webview, which closes Plex's sign-in too early on iOS.
  - **`[❌ Having trouble?]` / `[❌ Didn't work?]`** button on either path drops to a weak-PIN fallback: a 4-character code in a prominent code block + `[📋 Copy plex.tv/link]` button. User types the code manually into plex.tv/link.
- The polling loop now respects a cancellation flag in `user_data`, so the "Didn't work?" callback can interrupt an in-progress strong-PIN poll and start fresh with a weak PIN without leaking the prior poll or its message state.
- Strong-PIN poll window is back to ~28 min (matches the strong PIN's 30-min lifetime); weak-PIN fallback stays at ~14 min.
- Improved Seerr-rejection message ("Plex authorized you, but Seerr rejected the sign-in") to point users at the actual fix (admin needs to invite them).
- Success and timeout messages trimmed for brevity.

### Dependency
- **Bumped `python-telegram-bot[ext]` from `21.6` to `22.7`** (latest stable v22) to unlock Bot API 8.0's `CopyTextButton`. Otherwise drop-in for our handler patterns.

## [0.9.2] - 2026-05-26

### Fixed
- **`plex.tv/link` fallback now actually works.** v0.9.1 displayed the PIN code from a `strong=true` Plex request, which returns a 25-char hash that `plex.tv/link` rejects. Switched to `strong=false` so we get the 4-char human-friendly code that `plex.tv/link` expects. The deeplink auth URL still works the same way.

### Changed
- PIN poll window shortened from ~28 minutes to ~14 minutes to match the shorter 15-minute lifetime of `strong=false` PINs.

## [0.9.1] - 2026-05-26

### Fixed
- **`/link` blocked all other commands while it was waiting on Plex.** `cmd_link_consent` runs the PIN polling loop (`await asyncio.sleep(3)` per iteration), and PTB's default `concurrent_updates=False` meant every other incoming update queued behind it. So if anyone was mid-`/link`, commands like `/tickets` from anyone (including the admin) sat in queue until the link flow finished or timed out. Set `concurrent_updates(True)` on the Application builder, so updates now process in parallel. SQLite serializes its own access, httpx AsyncClient is concurrency-safe, and bot_data is read-mostly, so the change is safe across all existing code paths.

### Changed
- **Extended Plex PIN poll window from 5 minutes to ~28 minutes** to match the PIN's 30-minute lifetime. The previous 5-minute cap meant users who got distracted mid-flow lost their PIN even though Plex would still honor it.
- **Added `plex.tv/link` fallback to the `/link` message.** Some mobile setups (notably iPad/iOS with the Plex app installed) deep-link `app.plex.tv/auth` into the Plex app, which signs in but never shows the Allow Access consent screen. Users now also get the PIN code and the `plex.tv/link` manual entry URL as a guaranteed fallback path.
- **Admin web UI: `✓ Saved` marker fades out after ~4s.** The green confirmation next to a save button now animates to transparent (1s fade starting 3s after appearing) so the form looks clean again. Error markers still stay visible.

## [0.9.0] - 2026-05-26

### Added
- **In-Telegram ticket management.** `/tickets` now renders one `#N` button per open ticket. Tap a button → bot opens a detail message with the action buttons:
  - **Users** see `[💬 Reply]` for their own tickets.
  - **Admin** sees `[💬 Reply]` and `[✅ Close]`. Close opens a sub-menu: `[💬 With comment]` (post a closing comment, then resolve) / `[✓ Without comment]` (resolve immediately).
- **Reply from the webhook DM.** When the bot DMs you about a new comment on your ticket, the DM now includes a `[💬 Reply]` button (only if the ticket is still open per `issue.issue_status`). Tap to reply without going through `/tickets` first.
- User comments are posted via the per-user Plex token (correct Seerr attribution). Admin actions use the admin API key.

### Changed
- **Removed all user-facing Seerr URLs.** No more "View: http://..." link in the issue-creation reply, no more "View:" line in webhook DMs, no more "Manage in Seerr" footer in `/tickets`. The bot is now self-contained for users -- the only browser they need is the Plex sign-in popup during `/link`.
- **Removed legacy username-only link support.** Pre-v0.4.0 mappings (no `plex_token_enc`) are no longer accepted for any action. The `/issue` flow, `/tickets`, resolve follow-up, and ticket reply all require a Plex-OAuth-linked account. Affected users get the same "DM `/link`" prompt as anyone unlinked; their DB row stays around until they re-link (which UPSERTs it).
- Dropped the `[from Telegram: name ↔ seerr_user]` body-prefix attribution hack from issue creation and resolve-follow-up comments. With Plex OAuth required, attribution is correct natively in Seerr's UI.

### Migration
- Anyone still on a legacy username-only mapping will see "DM me /link first..." when they try to use the bot. They just need to run `/link` once.

## [0.8.4] - 2026-05-26

### Fixed
- **Hot reload was closing the new Seerr/Radarr/Sonarr clients instead of the old ones.** `_build_clients_from_settings` scheduled a close-task that read `bot_data["seerr"]` lazily; by the time the task ran, the new client was already in `bot_data`, so the new client got closed. Result: after a settings save, the next `/link` (or any per-user Seerr call) failed with `RuntimeError: Cannot send a request, as the client has been closed`. Now captures references to the old clients before swapping, then closes those specifically.

### Changed
- Save confirmation wording made consistent across all tabs. Default is now `Saved.` (was `Settings saved.` on Seerr/Auto-fix/Webhook tabs, while Telegram already said `Saved.`).

## [0.8.3] - 2026-05-25

### Changed
- Save confirmation now renders inline next to the relevant Save button (small green `✓ Saved`) instead of as a top-of-page banner. Errors render the same way in red. The page no longer shifts when a save lands.

## [0.8.2] - 2026-05-25

### Added
- **Usher Admin UI URL** setting on the Telegram tab. When set, the bot's startup DM links you back to the actual host (LAN IP, reverse-proxy URL, etc.) instead of the generic `<host>` placeholder. Tolerates URLs entered with or without a trailing `/admin`.
- **Per-user daily auto-fix limit** is now configurable on the Auto-fix tab (was hardcoded to 3). Validates positive integer. Admin still bypasses the limit.
- Auto-fix tab now has a short explanation of what auto-fix does, so the field set isn't context-free.
- Webui shows the Usher version (`v0.8.2`) in the top-right alongside a Log out button. Single source of truth in `_version.py`.

### Changed
- Removed the nav bar with "Settings" / "Log out" links. Top-right corner of the page is now: version + log out. Tab list immediately under.

## [0.8.1] - 2026-05-25

### Changed
- **Tabbed admin UI.** Settings page reorganized into five tabs: Telegram, Seerr, Auto-fix (Radarr/Sonarr/allowlist), Webhook, Account. CSS-only, no JS dependency.
- Each tab posts to its own endpoint (`/admin/telegram`, `/admin/seerr`, `/admin/autofix`, `/admin/webhook`) so saving one section can't accidentally clobber another. Re-renders the page with the same tab active so the workflow stays put.
- Webhook tab now shows the live webhook URL pulled from the request's `Host` header (works behind reverse proxies that pass `X-Forwarded-Proto`/`Host`) -- copy it directly into Seerr's webhook configuration.
- Account tab consolidates the password-change form, backup download, and restore upload.

## [0.8.0] - 2026-05-25

### Changed
- **Zero-env-var install.** `TELEGRAM_BOT_TOKEN`, `ADMIN_TELEGRAM_ID`, and Seerr settings all moved into the web UI. New installs start the container with no environment variables and complete setup in the browser at `http://<host>:8765/admin`.
- First-run setup page now collects: admin username + password, Telegram bot token, Admin Telegram User ID, Seerr URL, Seerr API key. Submission writes everything to `/data/settings.json` and restarts the container so the bot comes online.
- Settings page exposes Telegram bot token + Admin Telegram User ID. Changes to either trigger a 2-second container exit so Docker restarts the process with the new identity.
- Bot now runs in two modes: **setup-only** (just the aiohttp web UI, no Telegram polling) when settings are incomplete, and **full** (PTB + web UI + webhook) when configured.
- Unraid template stripped down to: App Data path, port mapping, optional `USHER_ENCRYPTION_KEY` (advanced). No more required env vars to fill in / re-enter every time the template is edited.
- `docker-compose.yml` mirrors the same: no env vars required by default.

### Migration
- Existing v0.7.0 installs upgrade transparently: on first v0.8.0 startup, `TELEGRAM_BOT_TOKEN` and `ADMIN_TELEGRAM_ID` env vars (still present from the v0.7.0 template) get migrated into `settings.json`. After that, you can blank those env vars in Unraid -- they'll be ignored.

## [0.7.0] - 2026-05-25

### Added
- **Slim admin web UI** at `/admin` on the same port as the webhook receiver (default `8765`). Features:
  - First-run flow at `/admin/setup` to create the admin username and password (pbkdf2_sha256, 600k iterations)
  - Settings page for Seerr / Radarr / Sonarr URLs and API keys, Seerr public URL, auto-fix allowlist, and webhook secret. **Hot reload** -- saving rebuilds the Seerr/Radarr/Sonarr clients in place, no container restart needed
  - Backup download: ZIP containing `settings.json`, `mappings.sqlite`, and `encryption.key`
  - Backup restore: upload that ZIP, atomic swap, container exits to pick up the new state
  - Change-password form
- `settings.py` module with `SettingsStore` (JSON-backed, env-var seed on first run), pbkdf2 password helpers, session-secret loader
- `webui.py` module with aiohttp routes, inline HTML, signed-cookie sessions (HMAC-SHA256, 7-day TTL)
- Stdlib-only auth (no new deps: pbkdf2 from hashlib, HMAC from hmac, sessions from json + base64)

### Changed
- Most settings moved from env vars to `/data/settings.json`. Env vars are still read once on first run as initial seeds, then ignored. **Existing installs upgrade transparently** -- current env vars get baked into `settings.json` on the next start.
- `SEERR_URL` and `SEERR_API_KEY` no longer required env vars; Usher will start with no Seerr configured and prompt users in Telegram + admin UI to fill them in
- Unified the webhook and webui under a single aiohttp `web.Application` and single HTTP server. One port covers everything.
- Webhook secret is now read from settings on every request (rotates without a restart)

### Notes
- The Unraid template now exposes the web UI via Unraid's "WebUI" button (top-right of the container card)
- A backup includes the encryption key. Treat backup ZIPs as secret -- anyone who has the file can decrypt the stored Plex tokens.

## [0.6.0] - 2026-05-25

### Added
- **Comment-reply notifications via Seerr webhook.** When someone replies to an issue inside Seerr's UI, Usher DMs the reporter on Telegram with the comment text and a link to the issue. Configure in Seerr: Settings → Notifications → Webhook, point at `http://<host>:8765/webhook/seerr`, enable the **Issue Comment** event.
- New aiohttp webhook server inside Usher, listening on `/webhook/seerr` (port `8765` by default). Also exposes `/healthz` for liveness checks.
- New env vars: `WEBHOOK_PORT` (default `8765`), `WEBHOOK_BIND` (default `0.0.0.0`), `USHER_WEBHOOK_SECRET` (optional; if set, requires matching Authorization header on incoming webhooks).
- `UserStore.find_by_plex_username` for mapping Seerr's `reportedBy_username` back to a linked Telegram user.

### Notes
- Usher silently drops webhook events for users it doesn't have a Telegram mapping for. Users on legacy username-only links still work for this -- as long as `plex_username` is on the record, comment notifications will route.
- Usher skips notifying the reporter when the commenter IS the reporter (no echo-back).
- Added `aiohttp==3.10.10` dependency.

## [0.5.2] - 2026-05-25

### Added
- `SEERR_PUBLIC_URL` env var. Optional reverse-proxy/public URL of Seerr used only in user-facing links (the `View:` URL after submitting an issue, and the `Manage in Seerr:` footer in `/tickets`). API calls always use `SEERR_URL`. If unset, falls back to `SEERR_URL` so existing setups keep working.

## [0.5.1] - 2026-05-26

### Fixed
- 401 Unauthorized on per-user issue submission. Cause: the cookie jar transfer between the admin client (used for `/auth/plex`) and the freshly created per-user client was unreliable. Now auth and subsequent calls happen on the same client so the session cookie persists naturally.

## [0.5.0] - 2026-05-26

### Added
- `/tickets` command. Users see their own open issues (sorted newest-first, up to 25). Admin sees all open issues with the reporter's name. Each entry shows ticket number, issue type, media title + year (with S/E for TV), and age. Footer links to Seerr's issues page for full management.
- `SeerrClient.list_issues(filter, take, as_plex_token)` and `get_media_title(media_type, tmdb_id)`.

### Notes
- Users on legacy username-only links can't use `/tickets` (no way to fetch their issues without per-user auth). Bot tells them to `/link` to enable it.

## [0.4.1] - 2026-05-26

### Changed
- `/link` consent text trimmed down. No more wall of security text, just a one-liner about what it does and a mention of `/unlink` to revoke.
- `/unlink` reply now explicitly tells the user the Plex token is removed from Usher's storage, and points to Plex's authorized-devices page if they want full revocation.

## [0.4.0] - 2026-05-26

### Added
- **Plex OAuth (PIN flow) for per-user Seerr attribution.** `/link` now walks the user through Plex's PIN authorization, stores the resulting Plex token (encrypted at rest via Fernet), and uses it to authenticate to Seerr per user. Issues, comments, and resolves are now correctly attributed to the actual reporting user in Seerr's UI -- not the admin.
- Consent prompt before linking, with explicit disclosure that the Plex token is stored and grants Plex account access.
- New `USHER_ENCRYPTION_KEY` env var. If unset, Usher generates a Fernet key on first run and persists to `/data/encryption.key`.
- New `plex.py` module (Plex OAuth + user info).

### Changed
- `/link` no longer takes a username argument. Run `/link` with no args and follow the OAuth prompt.
- `SeerrClient.create_issue` / `add_issue_comment` / `resolve_issue` accept an optional `as_plex_token` to authenticate as that user.
- Legacy username-only mappings still work but fall back to admin attribution. Users should re-link with the new flow to get true per-user attribution.

### Security
- Plex tokens stored in SQLite are now encrypted with Fernet (AES-128 CBC + HMAC-SHA256).
- New `cryptography==43.0.1` dependency.

## [0.3.0] - 2026-05-26

### Added
- Follow-up conversation after auto-fix completes. Bot DMs the reporter "Did this resolve the problem?" with [✅ Yes, close it] / [💬 No, add a comment] buttons. Yes calls Seerr's resolve endpoint and closes the issue. No prompts for a comment which gets posted to the Seerr issue. No second auto-fix is offered on the "No" branch -- the admin handles it from there.
- Same follow-up on timeout, with [💬 Add a comment] / [🙅 No, leave it] options.
- `SeerrClient.add_issue_comment` and `SeerrClient.resolve_issue`.

### Changed
- Admin (`ADMIN_TELEGRAM_ID`) now bypasses the daily auto-fix rate limit. Non-admin users still capped at 3/day.

## [0.2.0] - 2026-05-26

### Added
- Completion notifications for auto-fix. When an auto-fix triggers a re-download, Usher now polls Radarr/Sonarr every 60s and DMs (or replies in the originating chat) when the new file is imported. Sends a timeout notification after 6h if nothing arrives.
- Pending auto-fixes persist in SQLite (`pending_autofixes` table) and survive container restarts.

### Changed
- `RadarrClient.auto_fix` and `SonarrClient.auto_fix_episode`/`auto_fix_season` now return a third element with the IDs needed for polling.

## [0.1.1] - 2026-05-25

### Fixed
- Issues were being attached to the wrong media because the bot was passing TMDb IDs as Seerr's `mediaId`. Seerr's issue API uses its internal `media.id` (auto-increment), not TMDb. Fixed by reading `mediaInfo.id` from search results.
- Now bails out gracefully when a picked media isn't yet in Seerr's library (no `mediaInfo`), with a message telling the user to request it via Seerr first.

## [0.1.0] - 2026-05-25

### Added
- Telegram bot with `/start`, `/help`, `/link`, `/unlink`, `/issue`, `/status`
- Conversation flow for issue reporting (title search → media pick → season/episode picker for TV → issue type → description)
- Seerr API client (search, find_user, get_tv_seasons, create_issue)
- SQLite-backed user mapping store
- Reporter identity preserved by prefixing issue message bodies (Seerr's API doesn't honor userId attribution)
- Optional auto-fix via Radarr (movies) and Sonarr (TV episodes or whole seasons)
- Auto-fix allowlist (`ALLOWED_AUTOFIX_TELEGRAM_IDS`) with default-to-admin behavior
- Daily per-user auto-fix rate limit (3/day)
- Admin welcome wizard on startup; admin-only `/status` diagnostics
- Dockerfile + docker-compose.yml
- Unraid Community Applications template
