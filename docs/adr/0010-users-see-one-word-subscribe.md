# Users see one word, Subscribe

Users used to meet two words for one idea: a Subscription told you once when a title arrived, and a Follow told you about each new episode of a show. Two buttons on one card made people ask which to tap. Users now see only Subscribe, Unsubscribe and Subscriptions. Subscribing to a movie means "tell me when it arrives". Subscribing to a show means "tell me when it arrives and about each new episode after". No button or message a User sees says Follow, Unfollow, follows or following, and "Automatic follows" is now "Automatic subscriptions". A test scans the bot's text for the old words.

Inside, the two stores stay separate. Subscribe on a show writes a Follow, and an availability Subscription too when the show is not on the server yet. Subscribe on a movie writes an availability Subscription. Unsubscribe removes every row Subscribe wrote, and the Subscriptions list shows a show once however many rows it has. A show a User Followed before this change reads as Subscribed, with no data migration. Table names, store methods and callback data keep their old names, so buttons already sitting in chats keep working.

## Considered Options

- Merge the two stores into one table: one model, but a migration of every user's rows, a rewrite of the new-episode poller and its marks, and old buttons in chats would need new callback data.
- Keep both words and explain the difference in help text: no change to code, and the confusion stays.

## Consequences

The code and the screen use different words: a maintainer reading "follow" in the code is looking at what Users call Subscribe. The trade-off is that a show has two rows to keep in step, which every Subscribe and Unsubscribe path now does together.
