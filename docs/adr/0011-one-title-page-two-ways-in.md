# One title page, two ways in

Users could not find how to Subscribe. Search results and Trending showed number buttons that only started a Request, and Subscribe sat on a detail card behind a small picture button that neither list mentioned. A movie already requested answered a tap with "It's on its way" and no offer to Subscribe.

Requesting and Subscribing are two sides of one coin: one asks for a title the server doesn't have, the other asks to be told about it. So there is one title page, and both ways in lead to it: /request, for asking for something, and /trending, for browsing titles and Subscribing to them, a list the /discover Hub now opens too. The page shows the title's poster and details and the main button or buttons that fit its state: Request for a title nobody has asked for, Subscribe for one on its way or a show that is here, Request remaining seasons as well for a show on its way or here while a season is left to request (left out for a viewer whose season limit is smaller than the seasons left, which it could only fail), and Pick seasons follows it, each on its own row, while two or more are left, which opens the season picker with only the seasons left, and Watch now for a movie that is here when it has a link. One function, `title_buttons` in `bot/title_page.py`, decides those buttons from the title's state and the viewer's, so every way in shows the same buttons for the same title and viewer.

## Considered Options

- Keep all discovery in /request, with Subscribe added to its lists: one command, but its name says asking, and Users looking to Subscribe would not look there.
- A separate Discover with its own search and its own title card: each side simple on its own, but two searches and two cards to keep in step, and a title found in the wrong one would dead-end.

## Consequences

Either way in reaches the other's action: a title already requested offers Subscribe from /request, and a title nobody has requested offers Request from /trending. A title nobody has asked for offers no Subscribe, so nobody waits for something that will never come. The state rules live in one place, and a change to them changes every way in at once.
