# Dashboard guide

`./run.sh web` starts a web page for picking collections, styling the posters (for every poster, a whole section or
one collection), moving and resizing their text, choosing their artwork, setting how many titles each collection
holds, and making new collections from MDBList lists. Back to the [README](../README.md).

![The Design tab: one collection's poster with its text boxes, and the style settings](images/dashboard.jpg)

The [dashboard tour](screenshots.md) shows each tab and the sign-in page.

## Signing in

The first time it starts, CineSets makes an access key and keeps it in `data/web.json`, which only you can read.
In a terminal, the dashboard prints a link with the key on the end. Open it and you're signed in for 30 days on
that browser. Signing out ends that browser's session for good, even for a copy of its cookie, and leaves your other
devices signed in.

```bash
./run.sh web --link           # show the sign-in link again
./run.sh web --set-password   # sign in with a password of your own as well (12 characters or more);
                              # setting, changing or removing it signs everyone out
./run.sh web --new-key        # a new key: everyone is signed out and old links stop working
```

On Docker, put `docker compose run --rm cinesets` in front of `web ...`.

> [!TIP]
> The key sits after `#` in the link, so it never reaches your server or proxy logs. If you see the dashboard
> through Tailscale, a proxy or another computer, use that address with the same `#key=...` on the end.

What keeps other people and other sites out:

- It listens on this machine only (127.0.0.1) unless you ask for more with `--host`.
- Every request needs your session, which is an HttpOnly, SameSite=Strict cookie signed with a secret only this
  machine knows. It's marked Secure behind an HTTPS proxy that says the visitor used HTTPS (see
  [Reaching it from another computer](#reaching-it-from-another-computer)).
- Every request must also carry a header that other web sites can't add, so a page you visit elsewhere can't use
  your session.
- Wrong passwords are rate limited. The access key never is, so nobody can lock you out by guessing.
- Your media server's API key never reaches the browser.
- The page loads nothing from the internet.

## Designing

The Design tab has two modes:

- **Whole section:** pick a section, or **Every section**, and change the text, the font, the artwork and the
  poster colour, shade and tint for every poster in it.
- **Each poster:** pick one poster and change anything about it, including its artwork and its words.

The Artwork group in Style is Fixed, Random or Mosaic (a grid of the collection's own posters, 2 x 2 or 3 x 3), and
the previews show each one. On one poster, the Artwork card's Shuffle and Choose change the picture: on a mosaic
poster, Shuffle picks new posters for the grid and Choose is off, since it's for a single artwork. Automatic goes
back to what the next run would pick.

A poster's own settings win over its section's, which win over Every section. Streaming posters keep the service's
artwork, but can use another version of its logo where there is one (the Netflix N, the 2024 Prime Video logo,
the Apple TV logo and others), in its own colours or all white. `./run.sh logos` downloads every version.

## No sign-in, on this machine only

If you only ever use the dashboard on the machine CineSets runs on, you can turn sign-in off:

```yaml
web:
  sign_in: false
```

Or just for one run: `./run.sh web --no-sign-in`. It only works when the dashboard listens on 127.0.0.1, and then
it answers only that machine: a browser on it, or an SSH tunnel from your own computer (which needs a login to the
machine anyway). Requests that come through Tailscale, Caddy or the nginx setups below, or use another name for the
machine, are turned away. It isn't available for the Docker service, which listens on every address in its
container.

> [!WARNING]
> Never put a proxy in front of a dashboard with sign-in off. A proxy on the same machine that doesn't say it's a
> proxy (for example an nginx `proxy_pass` with no `proxy_set_header` lines) looks exactly like a browser on the
> machine, and the dashboard can't tell it apart. Keep sign-in on whenever anything sits in front of it.

## On the internet, behind the sign-in page

To reach it from anywhere, put it behind a reverse proxy with HTTPS (see
[Reaching it from another computer](#reaching-it-from-another-computer)) and tell CineSets it's public:

```yaml
web:
  public: true
```

Or `./run.sh web --public` for one run. The proxy has to serve HTTPS and send `X-Forwarded-Proto` (Caddy does on
its own; nginx needs the line shown below). Then:

- sign-ins are only taken over HTTPS;
- browsers are told to always use HTTPS;
- the session cookie is marked Secure;
- wrong passwords stay rate limited.

The dashboard believes `X-Forwarded-Proto` from whoever connects, so keep it where only your proxy can reach it: on
127.0.0.1, or on Docker published on the host's 127.0.0.1 as the example does. It warns when it starts if public
mode listens on other addresses.

Set a password of your own with `./run.sh web --set-password`, or use the access key link.

> [!WARNING]
> Keep CineSets updated if it's reachable from the internet, and think about adding your proxy's own sign-in in
> front (basic auth, Authelia, Authentik or similar) for a second lock.

## Lists and your own collections

The Lists tab shows the MDBList lists behind every collection, each linking to its page.

- **Add a list** to a collection, or **make a new collection** by pasting a list's address. CineSets shows how many
  titles the list has and how many of the type you pick are in your library before you save, and says when that's
  fewer than a run makes a collection from (`min_items` under `defaults`, 8 unless you changed it). A list with
  none in your library can't become a collection.
- **Your collections and added lists** go in `custom-collections.yml` next to `config.yml`. CineSets reads it as
  well as its own catalogue, so updating CineSets never overwrites them.
- **Removing** a collection there doesn't delete it from your server. `./run.sh remove --unpicked` does that.
- **Franchises** use fixed lists of films, so they can't take extra lists.
- **Franchise updates from TMDB:** paste a TMDB API key (free, at themoviedb.org, Settings, API) and franchises
  pick up a new film once it's out, from the next apply. CineSets checks the key with TMDB before saving it to
  `tmdb: api_key` in `config.yml`, and never shows it to the page again. Remove it to go back to the lists that come
  with CineSets. A key set in `CINESETS_TMDB_API_KEY` is changed there instead. This product uses the TMDB API but is
  not endorsed or certified by TMDB.

## Review changes

Save your picks, then choose **Review changes**. If you have a draft, the dashboard lets you save first
or compare the last saved version. Check the server, libraries, settings revision and index age at the top.
**Dry run** is the faster text report. It lists existing collections without reading each one's titles.

The detailed review reads up to 12 collections at a time. Open a row to see the titles to add or remove,
the poster status and any change of library. Seasonal deletions appear first and need confirmation.
A failed source or uncertain ownership can leave a row unavailable. If the dashboard cannot verify the
server listing, it disables Apply for the review.

Use **Select only this**, choose a section at the bottom or tick the changes you want. Apply checks
the saved selection against the server again before it writes. If the target, settings, index or live
membership changed, run the review again. A scheduled run remains independent of this selection.

Every Apply checks that the server kept all replacements before removing old titles or detaching a
library. It checks the result again after removals. If a write cannot be confirmed, check **Last run**
and refresh the library before retrying. Some additions may already be visible.

**Collections** can filter by server record, minimum, problems, season or custom entries. The server
and outcome filters reflect the last run. Use Review changes for a fresh comparison. A section
checkbox changes the entire section, including hidden rows. The toolbar acts on visible matches.
Select the separate box for future additions if you want a section to grow with catalogue updates.

## Matches and priority

**Matches** in Collections or Lists shows the source counts, duplicates, library matches, exclusions,
cap and minimum. Open **Resulting membership** for the final titles. On Silo, titles outside the
selected library drop out before the size limit. Use **Refresh library** in Lists to update the index.

If CineSets cannot read the configured libraries, you can still open Lists, edit settings and run
**Check setup**. Wait for any running job to finish, check the names in `config.yml` and verify the
connection. Choose **Refresh library** to resume previews, matching and runs. Restart the dashboard
if you changed the server connection or data folder.

Franchises try provider IDs before title and year, then an approximate name with a year within one year
of the requested date. **Strict matching** skips a name match with a conflicting known ID. Search the
library to pin the right title, or exclude a title. Pins get priority and still have to fit the selected
library, genre rules and limit. **Reset** removes a title choice. Choices save immediately to
`data/matches.json`. A server with a stable ID keeps its choices when its address changes.
Otherwise they follow the server type and address. When the same server first supplies an ID, CineSets
checks the library folders and chosen titles before moving those preferences to the new ID. If the
server record conflicts, or a choice has no server information, set the choices again and review
the resulting additions and removals before applying.

The arrows in Lists reorder sources, including built-in ones. Earlier lists fill a capped collection first.
The result appears below the row. **Undo** restores the previous order if nobody changed it since.
The dashboard stores priority in `custom-collections.yml`, so updating the catalogue can still add or retire
sources. A built-in list can move but cannot be removed here.

If one list goes stale, scheduled and command-line runs can still add titles from healthy lists to
spare slots in the same library. CineSets keeps existing members and defers removals and moves.
**Last run** identifies the affected source. Fix its access or update the lists, then review again.
A reviewed Apply never substitutes a smaller change for the one you selected.

## Last run and recovery

Open the log, then **Last run** for the latest successful Apply, failures and source freshness.
CineSets keeps 30 local Apply and restore summaries, including scheduled runs. It shows the next
expected run when its own scheduler has recorded a job. External cron times are unknown.
**Retry failed collections** reviews only the failed keys that are still picked. The scheduler retries
temporary failures after an hour, then doubles the wait up to the next regular run. Resolve ownership
conflicts before retrying.

**Preview restore** compares the current membership with a saved snapshot. CineSets keeps the latest
60 snapshots of nonempty collections and the rest of the run containing the 60th snapshot. A single
100-collection change keeps all 100 recovery points. Large runs can use more disk space.
Recovery points follow a server to a new address when CineSets can verify its type and stable ID.
Keep the same address when the server has no stable ID. Restore checks ownership, title availability, membership
and library placement before writing.
The definition must still exist, so put back a removed custom definition before trying to restore it.
A seasonal deletion can be recreated under a new ID. Previous links, artwork, ordering and other
server associations may be lost. Restore does not change the rules for the next Apply.

If a run stops, check **Last run** and the server before retrying. The dashboard waits up to eight seconds
for an active Restore when stopping. If Restore was interrupted, open **Preview restore** on the same
snapshot and confirm the remaining changes. Restore can resume from either side of its last request
or from the exact state left by the original Apply. That includes a scheduled run returning the collection
to that state. Large restores use batches of up to 40 titles on Emby and Jellyfin. Silo writes one title
at a time. You can save unrelated settings while Restore runs.

If the server kept only part of a batch, Restore stops to protect later edits. If Apply itself was
interrupted, a preview can show the differences without offering a Restore button. Check the live
collection before finishing Apply or reconciling the titles by hand.

Use **Check setup** in the log for connection, library, version and schedule checks. **Export check results**
downloads only the version, server type and status of each check. Library names, addresses, paths,
credentials and raw log lines stay out of the export.

## How many titles

"Most titles per collection" caps every collection, so with 25 none holds more than 25. It never makes one bigger:
a Top 20 stays 20. A whole section or a single collection can have its own number instead, higher or lower than
usual. Franchises always keep every film in their list. These are saved under `limits` in `config.yml`.

## Your settings

- **Saving:** writes the `posters`, `collections` and `limits` blocks in `config.yml` and leaves every other line
  and comment alone. The file stays readable by you only, and the old version is kept as `config.yml.bak`. Save
  also keeps words typed in a poster's Text card, which go in `custom-collections.yml`; two collections can't be
  given the same name.
- **Undo:** Ctrl+Z (Cmd+Z on a Mac), or the arrows above the poster, steps back through design changes, and
  Shift+Ctrl+Z (Shift+Cmd+Z) steps forward again. Removing a list, "Use the usual words" and resetting a design
  each offer Undo too.
- **Two people at once:** if `config.yml` changed after you opened the dashboard (another tab, someone else, or a
  hand edit), saving says so instead of overwriting the changes. Reload, then save again.
- **Artwork:** choices are saved as soon as you make them, in `data/state.json` with the rest of CineSets' record,
  and `--reshuffle` leaves them alone. Keep the `data/` folder, as the README says.
- **When posters change** depends on the next Apply or scheduled run. Saving a design changes the
  local preview. Review changes tells you whether the server still needs a poster upload. Docker reads
  your configuration again before every job.

## Reaching it from another computer

Keep the dashboard on 127.0.0.1 with sign-in on, and put something in front of it that adds HTTPS. Every change to
CineSets is tested with the Caddy and nginx setups below, on their own name and under a path.

> [!TIP]
> Give the dashboard a name of its own, like `cinesets.example.com`, rather than a path on a site you already
> have. To a browser, everything else served on that name is the same site as the dashboard, so a page or script
> there could use your dashboard session. Keeping the cookie to the dashboard's path doesn't stop that.

| Way in | Who can reach it | HTTPS | `public: true` | Good for |
|---|---|---|---|---|
| [Tailscale](#tailscale) | your own devices on your tailnet | yes, with a real certificate | not needed | most people: private, nothing opened to the internet |
| [Caddy](#caddy) | anyone who can reach Caddy | yes, certificates handled for you | yes, if it's on the internet | your own domain |
| [nginx](#nginx) | anyone who can reach nginx | yes, with your certificate | yes, if it's on the internet | an nginx you already run |
| [An SSH tunnel](#an-ssh-tunnel) | you, with a login to the machine | not needed: it stays on the machine | not needed | now and then, from your own computer |
| [Your home network](#your-home-network) | anyone on your network | no | not needed | a network you fully trust |

> [!CAUTION]
> Don't open the port straight to the internet, and don't use `tailscale funnel`, which makes it public. If it
> must be reachable from the internet, use HTTPS, set `public: true`, and add your proxy's own sign-in on top
> (basic auth, Authelia, Authentik or similar).

Sign in by opening the sign-in link with the proxy's address in front: `https://cinesets.example.com/#key=...`.

### Tailscale

On the machine running CineSets, with the dashboard running:

```bash
tailscale serve --bg 8095
```

It's then at `https://<machine>.<tailnet>.ts.net/` for devices on your tailnet only, with a proper certificate.
Tailscale tells the dashboard the visitor used HTTPS, so the session cookie is marked Secure. If something else
already uses that address, give the dashboard its own port: `tailscale serve --bg --https=8443 8095`.
`tailscale serve reset` turns it off.

Or skip `serve` and listen on the machine's Tailscale address, plain http inside your tailnet:
`./run.sh web --host 100.x.y.z`.

### Caddy

Its own name, with HTTPS set up by Caddy:

```caddy
cinesets.example.com {
	reverse_proxy 127.0.0.1:8095
}
```

Or under a path of a site you already have. `handle_path` takes the path off before passing the request on:

```caddy
example.com {
	redir /cinesets /cinesets/
	handle_path /cinesets/* {
		reverse_proxy 127.0.0.1:8095
	}
}
```

Caddy tells the dashboard when the visitor used HTTPS on its own, so there's nothing else to add.

### nginx

Its own name:

```nginx
server {
    listen 443 ssl;
    server_name cinesets.example.com;
    ssl_certificate     /path/to/fullchain.pem;
    ssl_certificate_key /path/to/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8095;
        proxy_set_header X-Forwarded-Proto $scheme;    # required
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
```

Or under a path, inside the `server` block of a site you already serve over HTTPS:

```nginx
location = /cinesets { return 301 /cinesets/; }
location /cinesets/ {
    proxy_pass http://127.0.0.1:8095/;    # the slash at the end takes /cinesets off
    proxy_set_header X-Forwarded-Proto $scheme;    # required
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
```

> [!IMPORTANT]
> Keep the `X-Forwarded-Proto` line. It tells the dashboard whether the visitor used HTTPS, and it replaces
> anything a visitor sends in that header themselves. Without it, nginx passes on whatever the browser claims, so
> someone could sign in over plain http by pretending to be on HTTPS. `Host` and `X-Forwarded-For` are optional.

If nginx runs in Docker with its port mapped to a different one on the host, add `absolute_redirect off;` to the
`server` block, so the redirect from `/cinesets` keeps the port people use.

### With Docker

The `cinesets-web` service in `docker-compose.example.yml` publishes the dashboard on the host's own
127.0.0.1:8095.

- **A proxy on the host** (Tailscale, or Caddy or nginx installed on the machine) uses `127.0.0.1:8095`, exactly as
  above.
- **A proxy in its own container in the same compose file** uses the service's name instead:
  `reverse_proxy cinesets-web:8095` for Caddy, `proxy_pass http://cinesets-web:8095;` for nginx.
- **A proxy in another compose project** needs a Docker network both projects join (an `external` network), and
  then uses `cinesets-web:8095` too.

Sign-in has to stay on with Docker: the service listens on every address in its container, where sign-in off isn't
allowed.

### An SSH tunnel

From your own computer:

```bash
ssh -L 8095:127.0.0.1:8095 you@your-server
```

Then open the sign-in link on your own computer. It's already `http://127.0.0.1:8095/#key=...`.

### Your home network

`./run.sh web --host 0.0.0.0` listens on every address of the machine. It's plain http, so the sign-in travels
unencrypted on your network, and anyone there who gets the link can change your settings. Tailscale or a proxy
with HTTPS is better.

### Only the names you use

If you like, list the names you reach the dashboard by, and it turns away requests for any other name:

```yaml
web:
  hosts: [cinesets.example.com]
```

This guards against DNS rebinding, where another site points its own name at your machine so your browser talks
to the dashboard for it. This machine's own names (127.0.0.1, localhost) and IP addresses always work, so list
every other name you use: your proxy's, and `<machine>.<tailnet>.ts.net` if you use `tailscale serve`. An nginx
without `proxy_set_header Host $host` passes on the name in its `proxy_pass` line instead, so list that too if it
isn't 127.0.0.1 (`cinesets-web` on Docker, say). Without `hosts`, every name is answered. It applies with sign-in
on; with sign-in off, only this machine's own names are answered anyway.

## Keeping it running

By default the dashboard runs only while `./run.sh web` does. To have it always there, for example behind
Tailscale or a proxy:

<details>
<summary><b>Docker</b></summary>

Uncomment the `cinesets-web` service in `docker-compose.yml` (see `docker-compose.example.yml`) and run
`docker compose up -d`. It publishes the dashboard on the host's own 127.0.0.1:8095, for Tailscale or a proxy on
the host to pass on. Get the link with `docker compose run --rm cinesets web --link`.

</details>

<details>
<summary><b>systemd</b></summary>

Copy `deploy/cinesets-web.service` to `/etc/systemd/system/`, set `User` to the account that owns
`/opt/cinesets` (and the paths, if yours differ), then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now cinesets-web
./run.sh web --link
```

</details>

Logs from a service or container never show the key; `web --link` does.
