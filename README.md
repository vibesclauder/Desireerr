# Desireerr

A Seerr-style request app for adult scenes: [StashDB](https://stashdb.org), the community
database of porn scenes, performers and studios, on top of
[Whisparr](https://github.com/Whisparr/Whisparr) v3, the *arr for adult content (Radarr for
porn). Browse and search StashDB, filter scenes
by tags (all of them, any of them, or leave some out), performers, studios, dates and your
favourites, then request scenes. Approved requests go to Whisparr, which searches
Prowlarr and downloads them; each scene shows whether it's pending, requested, downloading
or available.

<details>
<summary><b>Screenshots</b> (covers blurred with the app's own setting, explicit titles left out)</summary>

Discover, for a new user with a few tags liked: the favourites rows say how to fill them.

![Discover](docs/screenshots/desktop-discover.png)

Under a scene: what the reels found, with each scene's similarity and taste points.

![Reels under a scene](docs/screenshots/desktop-scene-reels.png)

The Sommelier: how much each loved, liked or disliked tag counts.

![Sommelier](docs/screenshots/desktop-sommelier.png)

On a phone:

<img src="docs/screenshots/phone-discover.png" width="300" alt="Discover on a phone"> <img src="docs/screenshots/phone-scene.png" width="300" alt="A scene on a phone">

</details>

- **One file, standard library only.** `desireerr.py` is the server (Python 3.10+); `web/` is
  a plain JavaScript single-page app with no build step. The one extra: `cryptography`, for
  pushes to installed devices (`pip install -r requirements.txt`; the Docker image has it).
  Without it everything else works.
- **Everything is behind the login.** Covers are fetched through the server and cached, so
  the browser only talks to Desireerr. Covers can be blurred, and the tab title is a setting.
- **Users and approvals.** Admins approve requests, set favourite studios and change settings. Other users' requests wait for approval unless they're auto-approved.
- **Saved searches.** Any filter on the Scenes page (tags in and out, performers, studios,
  favourites) can request its new scenes every hour. Following a performer or studio is one
  too, so every request is made, and shown, in Desireerr.
- **Discover.** Trending, new and popular scenes, new ones with your favourite performers and
  with the tags you love or like, performers you might like (below), and what was added lately. StashDB's rows are kept for an
  hour (sooner if your feelings, favourites or follows change); Reload asks again now.
- **Scene pages.** The cast with their ages then and now (and a † for those who died), and
  reels at the bottom:
  - *Similar scenes with favourite performers*: scenes with the performers you love, like or
    follow. Each of them counts 10, or 25 if they're in this scene too.
  - *Discover similar scenes*: scenes with none of them, so the two reels never overlap. Each
    of this scene's performers in them counts 5.
  - *Together again*: other scenes with two or more of this cast, the most of them first.

  The first two look among StashDB's most popular scenes with this one's action tags and with
  those performers, and add the tags by how you feel about them (on a tag's page):

  | Tag | in the other scene | in both |
  |---|---|---|
  | Love | 4 | 10 |
  | Like | 2 | 5 |
  | Neutral | 0 | 1 |
  | Dislike | -5 | -5 |
  | Hate | never recommended | |

  Those points are scaled by how rare the tag is, so common tags don't drown the specific
  ones: a tag on 30,000 of StashDB's scenes counts as above, Blowjob (on a third of them) about
  a third, one on a few hundred more than double, up to three times. A disliked tag takes off 5
  however common it is. Each tag's scenes are counted once a week, in the background.

  A scene with a disliked tag is never in the first reel, and in Discover only if the tags
  you love and like outweigh its disliked ones.
- **What you want to see.** Each user picks an orientation (asked at the first login, changed
  at the top of Settings): straight man (lesbian scenes too, if ticked), straight woman, gay
  man, lesbian, everything, or a custom set of straight, lesbian, gay, bisexual, trans, solo
  women and solo men. Other kinds of scene are hidden everywhere, saved searches don't request
  them, and the Performers page starts with the gender you'd look for. StashDB can't filter
  scenes by gender, and only about one in seven has an orientation tag, so Desireerr tells a
  scene's kind itself: StashDB's Orientation and Group Makeup tags first (Straight, Twosome
  (Lesbian), Threesome (BGG)...), else the performers' genders. A scene that credits only
  women but has a tag like Blowjob or Cumshot counts as straight (POV scenes rarely credit
  the man); one that can't be told always shows.
- **Find performers** by name, gender, country, ethnicity and the years they were born in
  (1987 to 1989, say), most popular, youngest or newest first. That's all of StashDB's
  performer filters that work: it takes hair, eyes, breasts, cup, height, career and tattoos
  but ignores them. A performer's country links to the others from there.
- **Similar performers.** StashDB has no such search, and ignores most of its looks filters,
  so Desireerr scores them itself: out of 100, how alike two performers are by country (25),
  when they started (20), hair (15; black and brunette are close), birth year (10), ethnicity
  (10), height (8), breasts natural or not (5), cup (4) and eyes (3), counting only what both
  profiles have. It looks among the 300 most popular of the same country (else ethnicity) and
  200 of their co-stars (who get 5 more). The best 30 also get your taste for their 12 newest
  scenes, on average.
  - A performer's page shows the ones most like them: looks, country and era first, your
    taste only nudging (times 0.3). Abbie Cat gets the Hungarian brunettes of the late 2000s.
  - Discover's *Performers you might like*: like the ones you loved lately (ten of them), taste
    counting more (times 3), three at most like any one of them, none you have a feeling for or
    follow already.
- **Pushes, Watch, stalled requests.** Pushes to the devices Desireerr is installed on (Web
  Push) or through ntfy, like Seerr's (or discreet ones), a Watch
  button that opens downloaded scenes in Jellyfin, and a nudge for requests no release turns
  up for.

It needs a Whisparr v3 to send requests to (on the same machine or one it can reach), a
StashDB account for its API key, and, if you like, Jellyfin and an ntfy topic.

## Install

On a Linux machine with Python 3.10 or later and systemd, as the user it should run as:

```sh
gh repo clone vibesclauder/desireerr ~/desireerr
mkdir -p ~/.config/systemd/user
cp ~/desireerr/systemd/desireerr.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now desireerr
```

The service runs as you (user units need `loginctl enable-linger $USER` to start at boot). Open `http://<server>:5056`. The first visit asks
for a setup code, so nobody else on the network can create the admin account first:

```sh
cat ~/.local/state/desireerr/setup-code
```

Then create the admin and paste your StashDB API key (stashdb.org → your profile → API
key). It can also be added later under Settings.

To skip that page (from a setup script of your own, say), give the admin login and the key
through the environment, never the command line:

```sh
DESIREERR_ADMIN_USER=alice DESIREERR_ADMIN_PASSWORD=... DESIREERR_STASHDB_KEY=... \
    python3 ~/desireerr/desireerr.py init
```

Run again with a new password, it updates that admin. An admin made on the first-visit page
and a key changed in Settings are left alone. `DESIREERR_JELLYFIN_KEY` sets a Jellyfin API
key the same way (a new one given later replaces it, unless one was set in Settings),
`DESIREERR_JELLYFIN_LINK` and `DESIREERR_JELLYFIN_LINK_FRAMED` the Watch button's two addresses
(see [Watch in Jellyfin](#watch-in-jellyfin)), and `DESIREERR_NTFY_SERVER` (https://ntfy.sh if not given) with `DESIREERR_NTFY_TOPIC` the ntfy
topic for its pushes.

**Whisparr.** Its address is `http://localhost:6969` unless set in Settings. Its API key, if
none is set there, is read from Whisparr's `config.xml`: the one `DESIREERR_WHISPARR_CONFIG`
names (for a Whisparr in a container, its config folder), else `~/.config/Whisparr/` or
`/var/lib/whisparr/`. To name it, a drop-in:

```sh
mkdir -p ~/.config/systemd/user/desireerr.service.d
printf '[Service]\nEnvironment=DESIREERR_WHISPARR_CONFIG=/path/to/whisparr/config.xml\n' \
    > ~/.config/systemd/user/desireerr.service.d/whisparr.conf
systemctl --user daemon-reload && systemctl --user restart desireerr
```

If ufw is on, open the port to the LAN (and the tailnet, if you use Tailscale):

```sh
sudo ufw allow from 192.168.1.0/24 to any port 5056 proto tcp comment 'Desireerr'
sudo ufw allow in on tailscale0 to any port 5056 proto tcp comment 'Desireerr'
```

On a phone, open it and "Add to home screen" for an app icon.

**Framing.** No other page may show Desireerr in a frame (a dashboard that embeds its apps,
say) unless `DESIREERR_FRAME_ANCESTORS` allows it: origins apart by spaces or commas
(`https://start.example http://*.lan:*`), and `same-host` for any page on the host Desireerr
was reached by, on any port. An embedding page that wants to follow Desireerr's address
gets its path in a message.

## How requests reach Whisparr

- **Request a scene:** if Whisparr already has it (unmonitored, say from a performer's back
  catalogue), it's monitored; otherwise it's added by its StashDB ID with the
  quality profile and folder from Settings. Then Whisparr searches for it right away, unless
  that's switched off in Settings (then only the RSS feed can grab it).
- **Favourite performers are the ones you love or like** (below), each user their own, plus
  those you follow. They make Discover's "New scenes with favourite performers" (none with a
  tag you hate or dislike) and the reel of them under a scene. Nothing is downloaded for them.
  Desireerr doesn't read StashDB's favourite performers: the first time it runs, the ones
  there become the first admin's liked performers, and from then on a performer an admin
  loves or likes becomes a favourite on the StashDB account (and stops being one when no
  admin does), for other tools that read it. (Whisparr's own StashDB import list, if you
  switch it on, adds them to Whisparr, with their whole back catalogue.) The Scenes page's
  "Loved or liked performers" filter and "Loved or liked only" on Performers use that StashDB
  list, so they show the admins' (for one admin, their own).
- **Favourite a studio** (admins, the heart): saved on your StashDB account, and nothing else:
  a filter on Scenes and Studios, and for saved searches.
- **Tag feelings** (anyone): love, like, neutral (the default), dislike or hate. Click any tag
  to pick one right there (its magnifier opens the tag's scenes), or use the tag's page.
  StashDB has none, so Desireerr keeps them, per user. They weigh in the reels under a scene
  (above) and in Discover's "New with tags you love or like": of the newest 100 scenes with
  any of them, those they weigh most in first (loved 4, liked 2, both by rarity; disliked -5; hated
  never).
  Every scene card shows your taste for it (✦): what its tags add, a loved one 4 and a liked
  one 2 (times its rarity, see Scene pages), a disliked one -5, and a ban sign for a hated one;
  and what its performers add, by how you feel about them (on their page, the same five
  feelings): loved 8, liked 4, disliked -4 (nothing hidden: for someone in everything you don't
  care for), hated never recommended. Without a feeling, one you follow counts as
  liked, and one whose scenes you request up to that (0.29 of it after one request, 0.65 after
  three; a request counts half after a year, so those fade). Loved and liked performers are
  favourites; disliked and hated ones aren't, even if you follow them. Performers add up, except in a video cut together from several scenes
  (StashDB's Compilation or Multiple Scenes tag), where only the best and the worst count. A
  scene's page lists the tags and performers that make it; the Performers page, yours. Sort by *Your taste* to see the newest 500 scenes
  that match the filters, best first; a performer's page does that to start with (Settings,
  Your taste: or newest first). In the reels under a scene, a similarity score (two
  circles) sits above it: what they're ranked by.
  **Sommelier mode** (Settings, Your taste) fine-tunes it: a Sommelier page lists the tags
  you love, like or dislike, each with what it's worth (its points and rarity, as above) and
  a multiplier from 0.25× to 4× that scales it wherever your taste counts: scene cards, *Your
  taste*, Discover, the reels under a scene and the performers you might like. Turned off,
  the multipliers are kept but don't count. Its *Reset score cache* button scores Discover's
  rows (kept for an hour) and the lists you go back to (for 15 minutes) anew.
  The tags you love or like are your favourite tags: a filter, "With any of the tags I love
  or like" on Scenes (and saved searches, which use them as they are at each check), and the
  top of the Tags page. Wherever tags are listed, they show how you feel about them.
  StashDB takes one tags condition per search: with tags picked as well, the favourites go
  to StashDB and the picked tags are checked by Desireerr, so pages can come back short
  (with a single favourite tag and "All tags", it's one exact search).
- **Follow a performer or studio** (anyone): a saved search for its scenes released from today
  on (it's listed under Saved searches as "Following …"), so each new scene becomes a request
  of yours, approved or waiting like any other. Whisparr itself follows nothing: whatever it
  followed before is taken over this way (by the first admin, from the same date) and
  switched off there. Older scenes can still be requested one by one; unfollowing keeps the
  requests made so far.
- **Status** comes from Whisparr's library and queue, refreshed every two minutes:
  *available* (has a file), *downloading* (in the queue, with progress), *requested*
  (monitored, waiting for a release), *pending* (waiting for an admin).
- **Stalled:** Whisparr searches once, when a request is approved; after that it only grabs
  a release that turns up in its RSS feed. A request still waiting after 7 days (Settings,
  Whisparr) is *stalled*: it's on the Requests page's Stalled tab, where the requester or an
  admin can **search again** (one or all) or **give up** (Whisparr stops wanting it; it can
  be requested again later). Stalled requests come in one push a day (from 10:00), naming
  the ones that stalled since the last.

  **The chip's colour and icon** show where that score stands for you, on a scale made from your
  own scores for the newest 500 scenes (the ones *Your taste* sorts), so a 30 can be a good
  match for one person and an ordinary one for another: the top 2% is *very warm* (bright), the
  next 8% *warm* (rose), the bottom 10% *cool* and the lowest 2% *cold* (violet, with a
  snowflake below zero), the rest plain. A small profile keeps to floors (warm from 4, very warm
  from 8, cool from −1, cold from −5). The scale is measured again when your feelings change.
  A **flame** in place of the ✦ means a scene with a tag you love, nothing you dislike or hate,
  and a performer you want: filled and glowing for a loved performer, an outline for a liked or
  followed one.

## Saved searches

On Scenes (or a tag's, performer's or studio's page), open Filters, pick tags, performers,
studios or favourites, and press **Save search**. Every hour, scenes released from the date
you pick that match are requested: new ones, and older ones tagged later so they match.

- Requests are made as you, so the usual rule applies: admins' and auto-approved users' go
  straight to Whisparr, everyone else's wait. **Ask first** leaves them pending anyway.
- Scenes Whisparr's metadata doesn't have yet (new StashDB scenes take about a day) are tried
  at each check for two weeks, and not counted as failed. One check requests 25 at most.
- Scenes already in the library, wanted, or asked for before (even declined) are skipped, as
  are requests you removed.
- The list is under **Saved searches**: check now, pause, ask first, delete (its requests
  stay).

## Notifications

Settings, Notifications: pushes through [ntfy](https://ntfy.sh), for a request waiting for
approval, one made by a saved search, a scene downloaded, a request failed or stalled
(those are on to start with), and an automatic approval, an approval or a decline.

- They go to the topic set there (or given to `init`), on ntfy.sh or your own ntfy server.
  Subscribe to it in the ntfy phone app. Without a topic, nothing is pushed.
- **Discreet** (on to start with): the browser tab title and one line, "A request is ready.",
  with no title, name or cover. Off, they're like Seerr's: what happened, the scene, its
  studio and date, who asked, its cover, and a tap opens the scene.
- **Web Push**, to the phones and computers where Desireerr is installed: everyone turns it on
  for a device in Settings, Notifications. It needs HTTPS (a Tailscale name or a reverse
  proxy), and on an iPhone or iPad the app added to the Home Screen. The same events and the
  same discreet setting apply. An admin hears of requests waiting for approval and failing;
  whoever asked hears how their request went, except for what they did themselves. Pushes go
  only to the browsers' own push services (Google's, Mozilla's, Apple's, Microsoft's), and no
  cover is sent.
- Links use Desireerr's address from Settings, or else the one it was last opened at.

## Watch in Jellyfin

With a Jellyfin API key (Settings, Jellyfin; or `init`'s `DESIREERR_JELLYFIN_KEY`), available
scenes get a **Watch** button on their page and in Requests. It finds the scene in Jellyfin
by its file (Whisparr's path, or the file name if the two see different folders) and opens
it at Jellyfin's address: the one in Settings, or the host Desireerr is opened at, port 8096.
By default it opens a new tab; untick that in Settings to open Jellyfin in the same one.

**Inside a dashboard.** Shown in another page's frame (a dashboard that embeds its apps, see
[Framing](#install)), Desireerr uses the second address in Settings if there is one, and opens
it over the whole page, so you don't end up with Jellyfin squeezed into Desireerr's frame.
Either address may hold `{path}`, which becomes Jellyfin's page for the scene, URL-encoded
(`/web/#/details?id=…`); without it, that page goes on the end of the address. For a dashboard
that shows Jellyfin under its own bar and takes the page to open as a parameter:

```
https://dashboard.example/open/jellyfin?at={path}
```

### Scene details in Jellyfin (.nfo files and covers)

Desireerr also writes each downloaded scene's `.nfo` file beside the video (Settings,
Jellyfin, on by default): title, description, date, studio, StashDB's tags as genres, and
the performers as the cast, each with their StashDB photo, which Jellyfin shows on the cast
cards. The cover is `folder.jpg` in the scene's folder: Jellyfin takes it as the folder's and
the video's picture. (Whisparr's `screenshot.jpg` is renamed to it; without one, the scene's
picture comes from StashDB. A cover of your own stays.)

Whisparr's own metadata lists the performers without photos, and twice (Jellyfin shows them
as writers too), and in a *Home videos and photos* library its `screenshot.jpg` shows up as
a photo of its own beside the video. So Desireerr turns it off (Settings → Metadata → Kodi
(XBMC) / Emby) and back on when you untick this.

It checks every couple of minutes, writes up to 50 at a time (the scenes that lack its
`.nfo` or a cover), and with a Jellyfin API key has Jellyfin look at each one again right
away; new downloads are read on Jellyfin's next scan. A `.nfo` with Desireerr's comment at
the top is rewritten when needed, so edit the details on StashDB, not in the file.

The service's sandbox is read-only outside its own folders, so it needs Whisparr's root
folders writable: a drop-in with your root folders:

```sh
mkdir -p ~/.config/systemd/user/desireerr.service.d
printf '[Service]\nReadWritePaths=-/path/to/whisparr/root\n' \
    > ~/.config/systemd/user/desireerr.service.d/storage.conf
systemctl --user daemon-reload && systemctl --user restart desireerr
```

## Docker

Images are published to `ghcr.io/vibesclauder/desireerr` for amd64 and arm64: `latest` is the
newest release, `<version>` (say `1.4`) that release, and `dev` the experimental build of the
`dev` branch.

```sh
docker run -d --name desireerr --network host --user "$(id -u):$(id -g)" \
    -v ~/desireerr-data:/data -v ~/desireerr-cache:/cache \
    -v /path/to/whisparr/config:/whisparr:ro -e DESIREERR_WHISPARR_CONFIG=/whisparr/config.xml \
    -v /path/to/whisparr/root:/path/to/whisparr/root ghcr.io/vibesclauder/desireerr
```

Settings and requests are in `/data`, covers in `/cache`. Whisparr's root folders go in at
the same path as in Whisparr (for the `.nfo` files). `docker pull` for a new version.
`init` works the same way, its secrets through the environment:
`docker run --rm -e DESIREERR_ADMIN_USER -e DESIREERR_ADMIN_PASSWORD … ghcr.io/vibesclauder/desireerr init`.
To try changes without a build, mount a checkout at `/code`: it runs instead of the built-in
copy. [torrent-box](https://github.com/vibesclauder/torrent-box) runs it like this, with a
switch for that, and follows the releases (or `dev`, if you say so).

## Releases

Work happens on `dev`; `main` is for releases only. A push to `dev` runs the tests and
publishes the `dev` image. A merge to `main` (bump `VERSION` in `desireerr.py` first, or it fails) runs
them again, publishes `latest` and the version's tag, and creates the release `v<version>` on GitHub
(its notes the commit subjects since the last one). Nothing else publishes.

## Files

| Path | What |
|---|---|
| `~/.local/state/desireerr/desireerr.db` | Settings (StashDB and Jellyfin keys included), users, sessions, requests, saved searches |
| `~/.cache/desireerr/images/` | Cover cache, trimmed to 2 GB |
| `~/.config/desireerr/stashdb_api_key` | Optional: a StashDB key in a file, used when none is saved in Settings |

Logs: `journalctl --user -u desireerr`.

## Development

```sh
python3 -m unittest discover -s tests
python3 desireerr.py --port 5099 --data /tmp/d/data --cache /tmp/d/cache
python3 tools/make_icons.py     # redraw the PNG icons after changing the logo
python3 tools/make_social.py    # GitHub's social preview, .github/social-preview.png
```

## Built with AI

Most of Desireerr's code, tests and documentation were written by an AI assistant,
[Claude](https://claude.com/claude-code) from Anthropic, working under the direction of the
maintainer, who decides what gets built, runs the result on a real setup and merges it. Claude
is credited as co-author on the commits. The code has a test suite (`python3 -m unittest
discover -s tests`) and runs against a real Whisparr, but it hasn't had the scrutiny of a
long-lived project: read it before you trust it with your network, and report what you find.
