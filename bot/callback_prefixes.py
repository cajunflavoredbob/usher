"""Single source of truth for the callback_data prefixes used in inline
keyboards and registered as CallbackQueryHandler patterns.

Convention: each constant is the literal prefix string used before `:<id>`
(or stands alone for fixed-shape callbacks like LINK_HELP).
"""
from __future__ import annotations

from typing import Final

# Ticket management (/tickets, webhook DMs)
TK_OPEN: Final = "tkopen"             # [#N] from the ticket list, or [📜 History]
                                      # in a ticket DM -> detail view
TK_REPLY: Final = "tkr"               # [💬 Reply] (top-level + comment-DM)
TK_FIX: Final = "tkf"                 # [🔧 Fix] sub-menu opener (admin)
TK_CLOSE: Final = "tkc"               # [✅ Close] sub-menu opener (admin)
TK_BACK: Final = "tkback"             # [⬅️ Back] in sub-menus
TK_BACK_LIST: Final = "tkbl"          # [⬅️ Back] in sub-menus of a list-opened detail card
TK_BACK_DM: Final = "tkbd"            # [⬅️ Back] in sub-menus of a new-Ticket DM
TK_BACK_HUB: Final = "tkbh"           # [⬅️ Back] in sub-menus of the Admin's Ticket
                                      # confirmation (keeps the Tickets Hub's back row)

# Sub-menu actions
TK_FIX_REDOWNLOAD: Final = "tkfd"     # delete + search
TK_FIX_MARK_FAILED: Final = "tkfm"    # blocklist + delete + search
TK_FIX_CONFIRM: Final = "tkfc"        # tkfc:<ticket_id>:<d|m>:<files> confirm a whole-season or
                                      # whole-show Redownload (d) or Mark Failed (m); <files> is the
                                      # episode file count the confirm screen named
TK_FIX_SUB_SEARCH: Final = "tkfs"     # Search subtitles (Subtitles Ticket)
TK_FIX_SUB_REPLACE: Final = "tkfr"    # Replace subtitles (Subtitles Ticket)
TK_FIX_SUB_SYNC: Final = "tkfy"       # Sync subtitles (Subtitles Ticket)
TK_FIX_SUB_LANG: Final = "tkfl"       # tkfl:<ticket_id>:<none|wrong|sync>:<code2>
                                      # the language picked for one of the three
TK_REPLY_RETRY: Final = "tkrd"        # [🔁 Try again] on a reply that failed to post:
                                      # posts the text already typed
TK_CLOSE_WITH_COMMENT: Final = "tkcc"
TK_CLOSE_DIRECT: Final = "tkcd"
TK_REPORTER_CLOSE: Final = "tkrc"     # tkrc:<ticket_id>[:yes|no] the Reporter's
                                      # Close of their own Ticket and its confirm
                                      # (global handler, gate-exempt)

# /link flow
LINK_CONSENT: Final = "link_consent"  # link_consent:yes / link_consent:no
LINK_PLATFORM: Final = "tklplat"      # tklplat:desktop / tklplat:mobile
LINK_HELP: Final = "tklhelp"          # fixed-shape "Didn't work?" callback
LINK_AGAIN: Final = "lnkag"           # "Try again" on a typed /link's failed sign-in
                                      # (conversation entry point, back to consent)
RELINK: Final = "relink"              # fixed-shape "Sign in to Plex again"
                                      # (revoked-Plex-token recovery)

# /issue flow
TICKET_MEDIA: Final = "media"
TICKET_SEASON: Final = "season"
TICKET_EPISODE: Final = "ep"
TICKET_EPISODE_PAGE: Final = "ep_page"
ISSUE_TYPE: Final = "type"
TICKET_AUTOFIX_OFFER: Final = "autofix"
TICKET_AUTOFIX_CONFIRM: Final = "confirm"
TICKET_SUBFIX_OFFER: Final = "subfix"  # subfix:<version>:<none|wrong|sync|no>
                                      # the Subtitle fix choice
TICKET_SUBFIX_LANG: Final = "sublang"  # sublang:<version>:<code2> its language
                                      # picker
TICKET_CANCEL: Final = "cancel"
TICKET_RESEARCH_PARENT: Final = "research_parent"

# /request flow
RQ_MEDIA: Final = "rqm"               # rqm:<version>:<media_type>:<tmdb_id>
# <stamp> on a season button is its title draft's; on rqgo/rqgo4k, its
# confirm's (bot/request_flow.py).
RQ_SEASON: Final = "rqs"              # rqs:<version>:<n>:<stamp> toggle a season
RQ_SEASON_NA: Final = "rqna"          # rqna:<version>:<n>:<stamp> unrequestable
                                      # season
RQ_SEASON_ALL: Final = "rqall"        # rqall:<version>:<stamp> select all
                                      # requestable
RQ_SEASON_DONE: Final = "rqdone"      # rqdone:<version>:<stamp> proceed to
                                      # confirm
RQ_GO: Final = "rqgo"                 # rqgo:<version>:<stamp> submit (standard)
RQ_GO_4K: Final = "rqgo4k"            # rqgo4k:<version>:<stamp> submit as 4K
RQ_PAGE: Final = "rqpg"               # rqpg:<version>:<screen> result paging
RQ_INFO: Final = "rqi"                # rqi:<version>:<media_type>:<tmdb_id>
                                      # picture button on lists drawn before
                                      # the numbers opened the title page
RQ_INFO_DISMISS: Final = "rqx"        # dismiss a detail card (global handler)
RQ_CANCEL: Final = "rqcancel"         # rqcancel:<version> (bare via /cancel)
RQ_FROM_TICKET: Final = "rqfi"        # rqfi:<media_type>:<tmdb_id> jump from
                                      # the /issue not-in-library dead-end
RQ_FROM_ISSUE_MARK: Final = "i"       # trailing rqfi:<media_type>:<tmdb_id>:i
                                      # on the /issue dead-end's button only
                                      # (older /issue buttons, and
                                      # older /trending lists, have three
                                      # parts)
RQ_REMAINING: Final = "rqrem"         # rqrem:<tmdb_id> "Request remaining seasons"
                                      # (detail card, availability notice)
RQ_REMAINING_GO: Final = "rqrgo"      # rqrgo:<tmdb_id> its confirm's Send
RQ_LIST_CANCEL: Final = "rqlc"        # rqlc:<request_id> cancel from /requests
TITLE_REQUEST: Final = "tpr"          # tpr:<media_type>:<tmdb_id> a title page's
                                      # Request and Request in 4K
TITLE_GO: Final = "tpgo"              # tpgo:<version>:<media_type>:<tmdb_id>
                                      # Request on a page opened from a
                                      # /request search
TITLE_GO_4K: Final = "tpgo4k"         # tpgo4k:<version>:movie:<tmdb_id> its
                                      # Request in 4K

# Admin Request DM buttons (webhook DMs; see bot.request_admin)
RQ_ADMIN_APPROVE: Final = "rqap"      # rqap:<request_id> Approve (pending DM)
RQ_ADMIN_DECLINE: Final = "rqdc"      # rqdc:<request_id> Decline (pending DM)
RQ_ADMIN_RETRY: Final = "rqrt"        # rqrt:<request_id> Retry (failed DM)

# /trending browse
DV_CATEGORY: Final = "dvc"            # dvc:<category> switch browse list
DV_PAGE: Final = "dvp"                # dvp:<version>:<screen> browse paging
DV_INFO: Final = "dvi"                # dvi:<version>:<media_type>:<tmdb_id>
DV_GENRE_TYPE: Final = "dvg"         # dvg:<version>:<media_type> genre picker
DV_GENRE: Final = "dvr"              # dvr:<version>:<media_type>:<genre_id>
DV_SIMILAR: Final = "dvs"            # dvs:<media_type>:<tmdb_id> more like a card's title
PLEX_WATCHLIST_ADD: Final = "pwl"    # pwl:<media_type>:<tmdb_id> card's Plex watchlist
MYSTATS: Final = "mys"                # "📊 My stats" in the Trending list

# Availability subscriptions
SUBSCRIPTION_ADD: Final = "subadd"    # subadd:<media_type>:<tmdb_id>
SUBSCRIPTION_DEL: Final = "subdel"    # subdel:<id> from /subscriptions
SUBSCRIPTION_UNDO: Final = "subun"    # subun:<media_type>:<tmdb_id> Unsubscribe on a movie card

# Follows (a standing ask for each new episode of a show; users see them as
# Subscribe and Unsubscribe, see ADR 0010)
FOLLOW_ADD: Final = "folad"           # folad:<tmdb_id> Subscribe to a show (card, notices)
FOLLOW_DEL: Final = "foldl"           # foldl:<tmdb_id> Unsubscribe from a show (card, notices, pings)
FOLLOW_REMOVE: Final = "folrm"        # folrm:<id> Unsubscribe from the Subscriptions list

# Admin provisioning (/invite, /uninvite, the Admin Hub's Shares)
INV_LIB: Final = "invl"               # invl:<version>:<section_id> toggle
INV_ALL: Final = "inva"               # inva:<version> select all libraries
INV_DONE: Final = "invd"              # invd:<version> proceed to confirm
INV_GO: Final = "invgo"               # invgo:<version> send the invite
INV_CANCEL: Final = "invx"            # invx:<version> cancel the invite flow
UNINV_GO: Final = "uninv"             # uninv:<share_id>:<a|p> confirmed removal
UNINV_KEEP: Final = "uninvk"          # dismiss the /uninvite confirm card
SHARE_VIEW: Final = "shv"             # shv:<share_id> one Share's view
SHARE_REMOVE: Final = "shrm"          # shrm:<share_id> Remove -> confirm card
INV_EXPIRY: Final = "invex"           # invex:<version>:<days> pick an Expiry (0 = never)
SHARE_EXPIRY: Final = "shex"          # shex:<share_id>[:<days>] Set expiry picker / choice (0 = clear)
SHARE_EXTEND: Final = "shext"         # shext:<share_id>[:<14-digit date>] Extend 30 days (expiry reminder)
SHARE_LET_END: Final = "shend"        # shend:<share_id> Let it end (expiry reminder)
SHARE_REMOVE_NOW: Final = "shnow"     # shnow:<share_id> Remove now (expiry reminder)
                                      # -> confirm on the same DM
SHARE_REMOVE_YES: Final = "shnoy"     # shnoy:<share_id> the confirm's Remove
SHARE_KEEP: Final = "shnok"           # shnok:<share_id> the confirm's Keep (puts
                                      # the reminder back)
SHARE_RETRY: Final = "shrty"          # shrty:<share_id> Retry on the job's failure alert
                                      # (removes only while the date is still due)
SHARE_REMOVE_RETRY: Final = "shnor"   # shnor:<share_id> Retry after a failed Remove now
                                      # (removes unconditionally)
SHARE_AUTOFIX: Final = "shaf"         # shaf:<share_id>:<a|r>:<telegram_id> the Share view's Auto-fix button
                                      # (a puts their Telegram ID on the Auto-fix list, r takes it off)
SHARE_MATCHES: Final = "shq"          # shq:<page> Prev/Next of typed /uninvite
                                      # matches (search text in user_data)

# Post-autofix resolve follow-up
RESOLVE: Final = "resolve"            # resolve:<ticket_id>:yes|no|skip
FOLLOWUP_ANSWER: Final = "tkfu"       # tkfu:<ticket_id>:yes|no the Reporter's
                                      # answer to "Is it working now?" (global
                                      # handler, gate-exempt)
ASK_ADMIN: Final = "askadm"           # askadm:<ticket_id> "Ask the Admin to try a
                                      # different release" (global handler)

STUCK_PING: Final = "stkp"            # stkp:<s|r>:<downloadId> "Ping the Admin" on a
                                      # Fix or Request Progress card with a Stuck download
                                      # (global handler, gate-exempt)
STUCK_REMOVE: Final = "stkr"          # stkr:<s|r>:<downloadId> "Remove, block and
                                      # search again" on the Admin's Stuck download
                                      # DM (global handler, gate-exempt, Admin only)
STUCK_IMPORT: Final = "stki"          # stki:<s|r>:<downloadId> "Import as S02E05" on
                                      # the same DM (global handler, gate-exempt,
                                      # Admin only)

# Hubs (shared by every Hub; see bot.hub)
HUB_OPEN: Final = "hubo"              # hubo:<hub> "⬅️ <Hub>" back button:
                                      # re-render that Hub in place
HUB_RETRY: Final = "hubry"            # hubry:<step>[:<arg>] Try again for steps
                                      # re-run by hub_retry_*; other Try again
                                      # buttons reuse their entry callback
ACCOUNT_LINK: Final = "acclk"         # Account Hub "Link" button (enters the
                                      # link conversation)
ACCOUNT_UNLINK: Final = "accul"       # Account Hub "Unlink" button (opens the confirm)
ACCOUNT_UNLINK_GO: Final = "accug"    # the Unlink confirm's yes (does the unlink)
ACCOUNT_UNLINK_KEEP: Final = "accuk"  # a typed /unlink confirm's Keep
REQUESTS_NEW: Final = "rqhn"          # Requests Hub "New request" (request
                                      # conversation entry point)
REQUESTS_MINE: Final = "rqhm"         # Requests Hub "My requests" (global handler)
REQUESTS_TRENDING: Final = "rqht"     # an old Requests Hub "Trending" (global handler)
REQUESTS_SUBSCRIPTIONS: Final = "rqhs"  # Requests Hub "Subscriptions" (global
                                      # handler)
REQUESTS_FOLLOWS: Final = "rqhf"      # Requests Hub "Follows" (global handler)
REQUESTS_BEHALF: Final = "rqhb"       # Requests Hub "Request for someone" (Admin
                                      # only; request conversation entry point)
RQ_BEHALF_PAGE: Final = "rqbp"        # rqbp:<page> its Linked-user list paging
RQ_BEHALF_PICK: Final = "rqbu"        # rqbu:<seerr_user_id> a Linked user picked
REQUESTS_WEEK: Final = "rqhw"         # an old Requests Hub "Coming this week"; its
                                      # filter and paging use rqhw:<0|1>:<page>
DISCOVER_SEARCH: Final = "dchs"       # Discover Hub "Search" (request conversation
                                      # entry point)
DISCOVER_TRENDING: Final = "dcht"     # Discover Hub "Trending" (global handler)
DISCOVER_WEEK: Final = "dchw"         # Discover Hub "Coming this week"; its filter
                                      # and paging use dchw:<0|1>:<page>
DISCOVER_SUBS: Final = "dchb"         # Discover Hub "My subscriptions" (global
                                      # handler)
TICKETS_REPORT: Final = "tkhr"        # Tickets Hub "Report a problem" (new-Ticket
                                      # conversation entry point)
TICKETS_LIST: Final = "tkhl"          # Tickets Hub list button and a detail
                                      # card's "⬅️ Tickets": show the list
ADMIN_INVITE: Final = "admi"          # Admin Hub "Invite" (invite conversation
                                      # entry point)
ADMIN_SHARES: Final = "adms"          # adms:<page> Admin Hub "Shares" (page 0),
                                      # Prev/Next and "⬅️ Shares"
ADMIN_INACTIVE: Final = "admn"        # admn:<page> Shares list "💤 Inactive" (page 0)
                                      # and its Prev/Next (Tautulli linked only)
ADMIN_STATUS: Final = "admt"          # Admin Hub "Status" (global handler)
ADMIN_DIGESTS: Final = "admd"         # Admin Hub "Digests" (bare), and admd:<setting>
                                      # or admd:<setting>:<-1|1> a tap on its card
ADMIN_SETTINGS: Final = "adst"        # Admin Hub "Settings" (bare, and "⬅️ Settings"),
                                      # adst:<page> a Settings page, adst:<page>:<field>
                                      # a tap on one of its fields
DOWNLOADS_VIEW: Final = "dlv"         # Admin Hub "Downloads" and every Downloads
                                      # refresh (SABnzbd linked only)
DOWNLOADS_PAUSE: Final = "dlp"        # Downloads "Pause"
DOWNLOADS_PAUSE_30: Final = "dlt"     # Downloads "Pause 30 minutes"
DOWNLOADS_RESUME: Final = "dlr"       # Downloads "Resume"
DOWNLOADS_LIMIT: Final = "dll"        # dll:<percent> Downloads speed limit,
                                      # 0 = no limit
STOP_ASK: Final = "stk"               # stk:<token> a Now playing Stop button
                                      # -> confirm card (Admin, DM only)
STOP_GO: Final = "stg"                # stg:<token> confirmed Stop, no message
STOP_MSG: Final = "stm"               # stm:<token> Stop with the default message

# New-content notices
ACCOUNT_NOTICES: Final = "accnt"      # Account Hub "Notifications" (global handler;
                                      # the prefix keeps its old name)
NOTICE_TOGGLE: Final = "ntg"          # ntg:auto Automatic subscriptions switch,
                                      # ntg:digest_<slot> a Digest tick; ntg:coming_soon_<slot> a Coming soon tick;
                                      # ntg:cap_<n> and ntg:cscap_<n> titles per message (on the Digest and Coming soon pages);
                                      # ntg:digest an old card (opens the page)
NOTIFY_SUBS: Final = "ntsb"           # Notifications menu "Subscriptions"
NOTIFY_DIGEST: Final = "ntdg"         # Notifications menu "Digest"
NOTIFY_COMING_SOON: Final = "ntcs"    # Notifications menu "Coming soon"
NOTIFY_OPEN: Final = "ntop"           # an intro's settings button: the Notifications
                                      # menu as a new message (global handler)
DIGEST_INFO: Final = "dgi"            # dgi:<media_type>:<tmdb_id> a Digest
                                      # entry's detail card (global handler)

# Subtitle languages (Account Hub card)
ACCOUNT_SUBTITLES: Final = "accsb"    # Account Hub "Subtitles" (global handler)
SUBTITLE_PAGE: Final = "stp"          # stp:<page> Subtitles card, another page
SUBTITLE_TOGGLE: Final = "stt"        # stt:<code2> choose or drop a language
SUBTITLE_NONE: Final = "stn"          # stn Subtitles card's None button
# What a language code may look like in stt:<code2>: the route accepts it and
# the card offers only codes that match, so every button has a handler.
SUBTITLE_CODE_PATTERN: Final = "[A-Za-z0-9_-]{1,12}"

# Admin Broadcast (Admin Hub button -> conversation)
BROADCAST_START: Final = "bcst"       # Admin Hub "Broadcast" (conversation entry)
BROADCAST_SEND: Final = "bcss"        # preview card's Send
BROADCAST_CANCEL: Final = "bcsc"      # preview card's Cancel

# What's new DM (the Admin's, after an update)
WHATS_NEW_SEND: Final = "wnsd"        # wnsd:<version> Send to users
WHATS_NEW_SKIP: Final = "wnsk"        # wnsk:<version> Don't send
WHATS_NEW_VIEW: Final = "wnvw"        # wnvw What's new button on /help

# Access asks (a stranger asks the Admin for an Invite)
ACCESS_ASK: Final = "acsk"            # "Ask for access" on the rejected-sign-in
                                      # message -> preview card
ACCESS_SEND: Final = "acss"           # preview card's Send
ACCESS_CANCEL: Final = "acsc"         # preview card's Cancel
ACCESS_APPROVE: Final = "acap"        # acap:<ask_id> Admin DM Approve (invite
                                      # conversation entry point)
ACCESS_IGNORE: Final = "acig"         # acig:<ask_id> Admin DM Ignore
