# Setting up CineSets

Everything about installing CineSets, connecting it to your server, keeping it running and taking it off again.
Back to the [README](../README.md).

## What you need

- Python 3.9 or newer and git, on any machine that can reach your server (the server itself is fine). Or
  [Docker](#docker), which needs neither.
- An API key from your server, made by an administrator:

| Server | The address to give setup | Where to make the API key |
|---|---|---|
| Emby | the address you open it on, like `http://192.0.2.10:8096` | Dashboard > API Keys |
| Jellyfin | the address you open it on, like `http://192.0.2.10:8096` | Dashboard > API Keys |
| Silo | the address its web app opens on, like `http://192.0.2.10:8080` | Admin > API keys: a key for an administrator, with no scopes |

Running more than one server? Give each its own install: its own folder, `config.yml`, `data/` and schedule. They
share nothing, so one can't affect another, and each install only loads the code for its own server.

Every change is tested against real Emby 4.9 and 4.10, Jellyfin 10.10, 10.11 and 12.4, and a pinned Silo build,
and each week against the newest release of each. Emby is fully supported; Jellyfin and Silo are beta until more
people have run them. Plex is next.

## Install

```bash
sudo install -d -o "$(id -un)" /opt/cinesets
git clone https://github.com/blurbery/cinesets.git /opt/cinesets
cd /opt/cinesets && ./install.sh
```

The first line makes the folder and gives it to you, so everything after it runs as you. Run the installer and
CineSets as the user that owns the folder, not with sudo: files that root makes in there would stop that user's own
runs, so CineSets won't run as root in a folder that belongs to someone else. Root is fine where root owns the
folder, as in many LXC containers.

The installer does the rest:

1. It asks for your server's address and API key, and works out whether it's Emby, Jellyfin or Silo.
2. It finds your movie and TV libraries, and asks which to use and in what order. When a title is in more than one,
   the first library listed wins, so put your main ones first.
3. It asks which collections to make: a small selection to start with, the sections and single collections you
   choose, or every one. Then it can show you one of them, made of your own titles.
4. It downloads the streaming logos and does a dry run, which changes nothing.
5. It offers to create the collections, and to keep them updated: trending every 6 hours, charts and seasonal
   daily, and everything on Sundays.

Posters with Japanese, Chinese or Korean text need one more download, the font that draws it (Noto Sans CJK, about
38 MB, from GitHub). CineSets gets it by itself the first time a poster needs it, or `./run.sh fonts` gets it now
(`docker compose run --rm cinesets fonts` on Docker).

Then open the dashboard with `./run.sh web` to change collections and posters. Every setting is also explained
in `config.example.yml`.

## Checking the setup

`./run.sh check` (on Docker, `docker compose run --rm cinesets check`) looks over an install and says which setting to
fix. It covers the version, the server and its libraries, collections in `config.yml` that don't exist, the schedule
and how its jobs last went, the time zone, and how old the library index and the lists are. It changes nothing, and
exits with code 1 when something needs fixing.

Its first line has your server's address. Leave that line, and any library names you'd rather keep private, out of a
bug report. The rest never includes your API keys or the paths on your machine.

## Your server

### Emby and Jellyfin

Collections are server-wide, on the Collections page, in the order CineSets gives them. Nothing else to set up.

### Silo

Give setup the address Silo's web app opens on (port 8080 unless you changed it). If you give it Silo's
Jellyfin-compatible port, it finds Silo's own address for you. CineSets talks to Silo's own API, because the
Jellyfin-compatible one can't make collections.

- **Where collections go:** they're Silo library collections, and each one lives in one library, picked from
  where its titles are.
  - That's usually your main Movies or TV Shows library. Setup lists each type's biggest library first in
    `config.yml`.
  - A collection with at least two thirds of its titles in another library, like an anime or an international
    one, goes there instead.
  - A Silo collection only shows titles from its own library. Titles that are only in another library are left
    out, and the next ones on the list take their place.
- **Order:** collections are kept in Collections page order in each library. Collections CineSets didn't make
  keep their places.
- **Seeing them all:** Silo's server-wide Collections page shows up to 20 per library. Each library's "Explore
  all" shows them all.
- **The first `apply`:** Silo adds titles to a collection one at a time, so it takes a while on a big library.
  The first run also looks up each TV show's IMDb and TMDB ids once, so lists match the same shows they do on
  Emby, and keeps them in `data/silo-ids.json`. A show missing some of them is looked up again after a week.

### A self-signed certificate

If your server's `https://` address has a certificate CineSets doesn't trust (a self-signed one, say), it stops
and says so. Set `verify` under `server` in `config.yml` to the CA certificate file that signed it (a path relative
to `config.yml`'s folder; on Docker, one inside the container), or to `false` to skip the check, which is only wise
on your own network. It covers everything CineSets fetches from the server, Silo's artwork storage included.
Setup asks about it when it meets such a certificate: point it to the CA certificate file, skip the check, or stop.
It writes your answer into `config.yml`. Run without a terminal, setup stops and says so instead.

## A TMDB key (optional)

Setup also asks for a TMDB API key. With one, franchise collections pick up a new film once it's out, without
waiting for a CineSets update. Get it free at themoviedb.org: sign in, then Settings, API. Either the API key or the
longer read access token works. Press Enter to skip it: the franchises then use the lists that come with CineSets,
which are checked against TMDB every week. You can add or change the key later on the dashboard's Lists tab, in
`config.yml` under `tmdb: api_key`, or with `CINESETS_TMDB_API_KEY` in the environment. This product uses the TMDB
API but is not endorsed or certified by TMDB.

## Docker

Each release is published as `ghcr.io/blurbery/cinesets` for amd64 and arm64. The `3` tag follows every 3.x
release, `latest` follows every release, and `3.0.0` (say) stays on that version.

```bash
mkdir cinesets && cd cinesets
curl -fsSLo docker-compose.yml https://raw.githubusercontent.com/blurbery/cinesets/main/docker-compose.example.yml
# set PUID and PGID in docker-compose.yml to your user (id -u and id -g)
docker compose pull
docker compose run --rm cinesets setup     # your server's address and API key, and which collections
docker compose run --rm cinesets logos
docker compose run --rm cinesets check     # looks over the settings
docker compose run --rm cinesets plan      # a dry run: shows what would be made and changes nothing
docker compose up -d                       # creates the collections, then keeps them updated
```

Inside the container `127.0.0.1` is the container itself, so give setup your server's LAN address (port 8080 for
Silo). `up -d` runs the schedule from `config.yml`, the first time starting with everything straight away. When
each job last ran is kept in `data/`, so a restart carries on where it left off, and a job that didn't finish is tried
again after about an hour. If it did finish but some collections failed for a reason that may pass (a list that
didn't answer, say), only those are tried again, after an hour and then less and less often until the job's next turn.
Something that won't pass by itself, like a collection of your own with the same name, isn't retried: the log and
`check` list it as needing attention. `docker compose stop` lets it finish the collection it's on first, and if Docker's grace
period runs out nothing is lost, as the record is saved after each collection. Changes to
`config.yml`, from the dashboard or by hand, apply from the next job; restart the container only after changing
the `schedule` itself. Without a `schedule` in `config.yml` the default jobs run. One that is there but empty stops the
scheduler with a message, so stop the container instead if you don't want scheduled runs. Any command in the README works as `docker compose run --rm cinesets <command>`.

If you keep the dashboard running with the `cinesets-web` service, give it the same image tag, `TZ` and `env_file` as
`cinesets`. Otherwise seasonal collections can start and end on different days in each, or the dashboard can be
without a key that only the scheduler has. `check` compares the service it runs in with the scheduler:
`docker compose exec cinesets-web /app/docker-entrypoint.sh check`.

To build the image yourself instead, clone the repository, copy `docker-compose.example.yml` to
`docker-compose.yml`, swap its `image` line for the two `build` lines under it, and run
`docker compose build --pull` before `setup`. `--pull` fetches the newest Python base image, with its security
fixes; without it Docker keeps reusing the one it has.

More than one server on Docker: give each install its own folder with its own name, like `cinesets-emby` and
`cinesets-jellyfin` (Compose names the project after the folder, so two folders both called `cinesets` would
replace each other's containers). If you keep the dashboard running with the `cinesets-web` service, give each one
its own host port by changing the first number in `127.0.0.1:8095:8095`, like `127.0.0.1:8097:8095`, and point
Tailscale or your proxy at that port.

## Unraid, TrueNAS SCALE and Synology

Use the Docker image on these, with CineSets' folder somewhere that survives a reboot and an update:

- **Unraid** keeps its root filesystem in RAM, so `/opt` and the crontab are gone after a reboot. Use the template in
  `deploy/unraid/cinesets.xml`, which keeps everything in `/mnt/user/appdata/cinesets`. In Unraid's terminal:

  ```bash
  wget -O /boot/config/plugins/dockerMan/templates-user/my-CineSets.xml \
    https://raw.githubusercontent.com/blurbery/cinesets/main/deploy/unraid/cinesets.xml
  docker run --rm -it -e PUID=99 -e PGID=100 -v /mnt/user/appdata/cinesets:/config ghcr.io/blurbery/cinesets:3 setup
  docker run --rm -it -e PUID=99 -e PGID=100 -v /mnt/user/appdata/cinesets:/config ghcr.io/blurbery/cinesets:3 logos
  docker run --rm -it -e PUID=99 -e PGID=100 -v /mnt/user/appdata/cinesets:/config ghcr.io/blurbery/cinesets:3 plan
  ```

  The last one is a dry run, which changes nothing. Then add the container from the CineSets template (Docker, Add Container) and turn on its autostart. Use
  `docker run` as above for other commands too, rather than the container's console, which runs as root.
- **TrueNAS SCALE** can't install `python3-venv`, so the installer can't make its Python environment. Run the same
  `setup` and `logos` commands in its shell, with a dataset of your own in place of `/mnt/user/appdata/cinesets` and
  the apps user (`PUID=568`, `PGID=568`). Then add a Custom App with the image `ghcr.io/blurbery/cinesets:3`, that
  dataset mounted at `/config` and the same `PUID` and `PGID`.
- **Synology** has no git or sudo by default. Make a Container Manager project from `docker-compose.example.yml` in
  a shared folder such as `/volume1/docker/cinesets`, with `PUID` and `PGID` set to your DSM user. Setup needs a
  terminal: turn on SSH, sign in as an administrator and run the `setup` and `logos` commands above with `sudo` in
  front, your user's ids and `/volume1/docker/cinesets/config` in place of `/mnt/user/appdata/cinesets`. Then start
  the project.

## Keeping it updated

The installer can add the schedule to your crontab: Trending Top 20 every 6 hours, charts and seasonal daily,
and everything on Sundays. To run it from `/etc/cron.d` instead, `deploy/cron.example` has the same jobs: put the
user that owns the folder in it, not root. No cron on the machine (some NAS systems and minimal containers)? Run the
same commands from a systemd timer or another scheduler, or use Docker, which runs the `schedule` from `config.yml`.
CineSets takes its own lock, so overlapping runs wait for each other.

Each `plan` and `apply` ends with a line like `Summary: 3 created, 40 updated, 2 left as they are (below the
minimum), 1 failed`, and `Stopped early: ...` above it when it stopped to spare the server. It exits with code 1
when something failed or it stopped early, so cron mail, systemd and the dashboard show the problem. Collections
left as they are because too few of their titles are in your library don't count as failures.

In your own scripts, an empty `--only ""` or `--group ""` (an unset variable, say) is refused, never read as every
collection. `remove` takes one of `--only`, `--group`, `--unpicked` and `--all` at a time.

## Confirming an existing server

Keep `data/` with its server. New installations remember the server in `data/server.json`. A server that
provides a stable ID can change address and keep its collections. Otherwise CineSets checks its type and address.

Older installations may already have collections recorded in `data/state.json` without a server record. In
that case Apply and scheduled writes pause. Run `./run.sh plan` and check the server address, name and ID against your
record. If this is the same installation, use the single key printed in the message, for example
`./run.sh adopt --only m-rocky`, then run `./run.sh plan --details --only m-rocky`. The confirmation binds the
whole existing record to this server. Only confirm when the whole record belongs here. For another server,
choose a separate `data_dir`. Confirmation never adopts a new collection by name.

If no ID and name match, keep scheduled writes paused. Check the server, catalogue and backup first.
If the record is wrong, restore the correct backup. If you verified that every recorded collection was
deleted on this server, back up the whole data folder, then run `./run.sh forget KEY` for each obsolete
key in `data/state.json`. Forget removes the local record and leaves the server alone. Unpick any collection
you want to stay deleted, since Apply can recreate picked collections. Check `./run.sh plan` before
resuming the schedule.

CineSets uses a unique temporary name while creating a collection. If a request times out, a later run
can recognize that name and finish the work. If a delayed copy arrives after a replacement succeeded,
the extra copy can remain under its temporary name. Verify which ID is managed before removing any copy.

## Updating CineSets

Coming from 1.x or 2.x? Read [Moving to 3](#moving-to-3) first.

```bash
git pull && ./install.sh
```

The installer keeps your settings, skips the questions you've already answered and won't add a second schedule. It
also brings the Python packages to the tested versions in `constraints.txt`, and makes the Python environment again
if a Python upgrade broke it.

On Docker:

- with the published image: `docker compose pull && docker compose up -d`;
- with an image you build: `git pull && docker compose build --pull && docker compose up -d`.

After updating, run `check`, then `plan`. If the ownership check fails,
[confirm the existing server](#confirming-an-existing-server) before applying or resuming the schedule.

What changed is on the [Releases](https://github.com/blurbery/cinesets/releases) page.

### Moving to 3

Your settings, posters and record of collections carry over from 1.x and 2.x. Docker installs on the `:1` or `:2` tag
stay on 1.x or 2.x until you change it. `latest` moves to 3 at its next pull.

CineSets 3 checks which server your collections belong to, and older installs haven't recorded that yet. If yours has
made collections, `apply` and scheduled runs change nothing until you confirm the server once, in step 4.

1. Keep a copy of `config.yml`, `custom-collections.yml` (if you have one) and the `data/` folder. On Docker they're all
   in `./config`.
2. Coming from 1.x, if `config.yml` has a `schedule`, check that each job has `only`, `group` or both, or `all: true`
   for every picked collection, like `{every_hours: 168, all: true}`. A job with only `every_hours` stops the
   scheduler. The default schedule needs no change.
3. Update. With git, `git pull && ./install.sh`. On Docker, change the image to `ghcr.io/blurbery/cinesets:3` on every
   service in `docker-compose.yml`, `cinesets-web` included, then `docker compose pull`. On Unraid, edit the container
   and change the tag in Repository.
4. Run `plan`. If it asks, [confirm the existing server](#confirming-an-existing-server) with the command it prints. On
   Docker, run each command as `docker compose run --rm cinesets <command>`, like
   `docker compose run --rm cinesets adopt --only m-rocky`. On Unraid, use the `docker run` form
   [above](#unraid-truenas-scale-and-synology).
5. Run `check`, then `plan` again, and read what would change.
6. On Docker, start it again with `docker compose up -d`.

> [!IMPORTANT]
> Keep the `data/` folder (Docker: `./config/data`). It's how CineSets knows which collections are its own. If
> you lose it, restore a backup first. Without a backup, check each collection on the server before using
> `./run.sh adopt --only KEY`. Adoption by name gives CineSets permission to edit or delete that collection.
> A personal collection can have the same name.

<details>
<summary><b>Updating an older install</b></summary>

- **A `docker-compose.yml` you copied before the published image** still builds from the folder, and `git pull`
  doesn't change it. To use the published image, replace its `build: .` and `image: cinesets:local` lines with
  `image: ghcr.io/blurbery/cinesets:3` (and drop `pull_policy: never` from `cinesets-web`), then
  `docker compose pull && docker compose up -d`. You can also drop `container_name`.
- **Jobs with only `every_hours`** now need an explicit scope in `config.yml`. To update every picked collection,
  use `{every_hours: 168, all: true}` with your preferred interval. To limit a job, use `group`, `only` or both
  with comma-separated names. The scheduler checks every job before starting. If a setting is misspelled or a
  filter is empty, correct the job and restart the scheduler. An empty `schedule:` stops it too, where it used to run
  the default jobs: take the line out to use those.
- **Scripts that combine `remove` filters**, like `remove --unpicked --group kids`, now stop with a message. They used to
  delete everything that matched either one. Run one `remove` for each, and check the list it shows before you confirm.
- **A schedule in `/etc/cron.d` that runs as root**, from an older `deploy/cron.example`, now stops with a note in
  `logs/` when the folder belongs to another user. Put that user in place of `root` in the file, and give them back
  anything root made there: `sudo chown -R <user> /opt/cinesets`. The installer warns about both.

</details>

## Uninstalling

With the installer:

1. `./install.sh --uninstall` takes this folder's schedule out of your crontab (only this folder's, so other installs
   keep theirs) and shows what it took out. If you installed with sudo, it's in root's crontab:
   `sudo ./install.sh --uninstall`. It also tells you about anything else that runs from the folder:
   - a schedule in `/etc/cron.d`: `sudo rm /etc/cron.d/cinesets`;
   - the dashboard's systemd unit (`deploy/cinesets-web.service`):
     `sudo systemctl disable --now cinesets-web && sudo rm /etc/systemd/system/cinesets-web.service && sudo systemctl daemon-reload`.
2. `./run.sh remove --all` deletes the collections CineSets made. Everything else on your server is left as it was.
3. Delete the folder: `sudo rm -rf /opt/cinesets` (sudo because `/opt` belongs to root).

On Docker, in the folder with `docker-compose.yml`:

1. `docker compose down` stops the schedule (and the dashboard, if you run it).
2. `docker compose run --rm cinesets remove --all` deletes the collections CineSets made.
3. `docker image rm ghcr.io/blurbery/cinesets:3` removes the image (`cinesets:local` if you built it).
4. Delete the folder, `config/` included.

You can also delete the API key you made for CineSets on your server (Emby and Jellyfin: Dashboard > API Keys;
Silo: Admin > API keys).
