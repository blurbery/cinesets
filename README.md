<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="branding/cinesets-logo-dark-bg.png">
    <img src="branding/cinesets-logo-light-bg.png" alt="CineSets" width="400">
  </picture>
</p>

<p align="center">Automatic, beautiful collections for Emby, Jellyfin and Silo</p>

<p align="center">
  <a href="https://github.com/blurbery/cinesets/actions/workflows/ci.yml"><img src="https://github.com/blurbery/cinesets/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/blurbery/cinesets/releases/latest"><img src="https://img.shields.io/github/v/release/blurbery/cinesets?label=release" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-AGPL--3.0--or--later-blue" alt="Licence: AGPL-3.0-or-later"></a>
  <a href="https://discord.gg/3jcxk3vJ4X"><img src="https://img.shields.io/badge/discord-join-5865F2?logo=discord&logoColor=white" alt="Join the Discord"></a>
  <a href="https://github.com/sponsors/blurbery"><img src="https://img.shields.io/badge/sponsor-%E2%9D%A4-ea4aaa?logo=githubsponsors&logoColor=white" alt="Sponsor blurbery"></a>
</p>

<p align="center">
  <a href="docs/setup.md"><b>Setup</b></a> ·
  <a href="docs/preview.md"><b>Preview</b></a> ·
  <a href="docs/screenshots.md"><b>Dashboard tour</b></a> ·
  <a href="docs/architecture.md"><b>How it fits together</b></a> ·
  <a href="https://github.com/blurbery/cinesets/releases"><b>Releases</b></a> ·
  <a href="https://discord.gg/3jcxk3vJ4X"><b>Discord</b></a> ·
  <a href="https://github.com/sponsors/blurbery"><b>♥ Sponsor</b></a>
</p>

I made CineSets because I wanted my server's Collections page to look good without having to look after it.
It builds trending, streaming, genre, best of, kids, regional and seasonal collections, plus 114 franchises and
studios (89 movie franchises from fixed film lists, 14 more from public lists, 7 studios and directors and 4 TV
universes), from what's already in your library. Each one gets a matching poster, they stay in a set order and
they update on a schedule.

It only ever touches collections it made itself. Your films, shows, libraries, users and settings are left
alone. It talks to your server, public [mdblist](https://mdblist.com) lists, Wikimedia Commons (for the
streaming logos) and, only if a poster has Japanese, Chinese or Korean text, GitHub (once, for the font that draws
it), and that's it. No account, no tracking.

> [!NOTE]
> Emby is fully supported. Jellyfin and Silo work and are tested on every change, but they're beta until more
> people have run them. Plex is next.

## Quick start

You need Python 3.9 or newer, git and an API key from your server, made by an administrator.

```bash
sudo install -d -o "$(id -un)" /opt/cinesets
git clone https://github.com/blurbery/cinesets.git /opt/cinesets
cd /opt/cinesets && ./install.sh
```

The installer works out whether your server is Emby, Jellyfin or Silo, finds your libraries, asks which
collections you want, does a dry run and offers to make them and keep them updated. The
[setup guide](docs/setup.md) has each server's details, updating and uninstalling.

Prefer Docker? The image `ghcr.io/blurbery/cinesets` comes ready for amd64 and arm64, with a compose file and an
Unraid template: see [Docker](docs/setup.md#docker) in the setup guide, which also covers TrueNAS SCALE and
Synology.

## Commands

| Command | What it does |
|---|---|
| `./run.sh check` | Checks the connection, libraries, saved selections, schedule and source freshness |
| `./run.sh plan` | Shows matches, creations and seasonal deletions. Existing membership stays unverified |
| `./run.sh plan --details` | Compares live membership, library placement and poster changes without writing to the server |
| `./run.sh apply --retry-failed` | Retries only the failed collections from the last Apply that are still picked |
| `./run.sh apply` | Creates and updates the collections |
| `./run.sh posters` | Makes the posters only, with preview sheets in `data/samples` |
| `./run.sh web` | Opens the dashboard: pick collections, style the posters and choose their artwork |
| `./run.sh pick` | Asks which sections or collections you want and saves it in `config.yml` |
| `./run.sh list` | Lists every section and collection with its key, and what's picked |
| `./run.sh fonts` | Downloads the Japanese, Chinese and Korean font now, rather than the first time a poster needs it |
| `./run.sh apply --reshuffle` | Picks new random artwork, or new mosaic tiles, for the posters (with `artwork: random` or `mosaic`) |
| `./run.sh adopt --only KEY` | After a reinstall, take over one collection by name once you have checked it belongs to CineSets |
| `./run.sh remove --only KEY` | Deletes a collection CineSets made (`--unpicked` for the ones you unpicked, `--all` for all of them) |
| `./run.sh forget KEY` | Stops managing a collection and leaves it on your server as it is (`adopt` takes it back) |

Most commands take `--only key1,key2` or `--group streaming`. For `remove`, use **one** of `--only`, `--group`,
`--unpicked` or `--all`. An empty filter stops the command. `./run.sh --help` shows the rest.

**Upgrading an existing installation?** If CineSets asks you to confirm an older ownership record, verify the
server and follow the [upgrade instructions](docs/setup.md#confirming-an-existing-server) before applying.

## Dashboard

`./run.sh web` starts a web page where you pick collections, change the poster colours, shading, text and font,
drag and resize the title and label (for every poster, a whole section or one collection), shuffle or choose each
collection's artwork, set how many titles each collection holds, add MDBList lists or make new collections from
them, preview every poster, then save and apply. It prints a sign-in link; `./run.sh web --demo` tries it with
made-up artwork and no server.

Open **Matches** to see what passed the minimum and why a title was left out. **Review changes** compares
the saved picks with the server before you apply one collection, one section or any selection. The run log
includes [recent runs and recovery](docs/dashboard.md#last-run-and-recovery).

It listens on this machine only, needs you signed in and never shows your API key to the browser.
The [dashboard tour](docs/screenshots.md) shows each part of it, and the [dashboard guide](docs/dashboard.md) covers
signing in, reaching it from another computer (Tailscale, Caddy, nginx) and keeping it running.

## Franchises and TMDB

Franchise collections (Toy Story, John Wick, Alien and the rest) come from fixed lists of films, so a remake never
sneaks in. CineSets checks them against [TMDB](https://www.themoviedb.org)'s collections every week and ships new
films in its updates. Add your own TMDB API key (free, at themoviedb.org, Settings, API) and they pick up a new film
once it's out, without waiting for an update: setup asks for one, or paste it on the dashboard's Lists tab, or set
`tmdb: api_key` in `config.yml` or `CINESETS_TMDB_API_KEY`. It's optional: without a key, the lists that come with
CineSets are used.

This product uses the TMDB API but is not endorsed or certified by TMDB.

## Picking collections

The collections come in sections: trending and charts, genres, streaming, best of, kids and family, seasonal,
regional, and franchises and studios. Make them all, pick whole sections or pick single collections.
Use the dashboard, or `./run.sh pick` asks you a section at a time and saves your answer, or edit `collections`
in `config.yml`:

```yaml
collections:
  sections: [charts, genres, kids]   # or: all
  include: [m-oscars]                # single collections from other sections
  exclude: [s-trending]              # single collections to leave out
```

The [preview](docs/preview.md#sections) shows every section with its posters and keys. Unpicking a collection
doesn't delete it from your server, it just stops updating; `./run.sh remove --unpicked` deletes those.

## Poster style

Colours, shading, text, the font and where the text sits are settings under `posters` in `config.yml`, easiest
changed in the dashboard. New installs also give every server its
own random artwork from its library, so no two look the same (streaming posters keep their own look). With
`artwork: mosaic`, a poster's background is a grid of the collection's own posters instead
([preview](docs/preview.md#mosaic-artwork)). The [preview](docs/preview.md#poster-style) has pictures of every setting.

```yaml
posters:
  artwork: random    # or fixed, or mosaic: a grid of the collection's own posters
  mosaic: 3x3        # with artwork: mosaic, 3x3 or 2x2
  accent: auto       # each collection's own colour, or one for all: silver, orange, "#ff3366" and more
  shade: medium      # light, medium or dark
  title: gradient    # gradient, solid or white
  font: poppins      # or bebas-neue, cinzel-decorative, creepster and eight more
  align: left        # left or centre
  case: normal       # normal or upper
```

Every setting, `artwork` included, works for every poster, a whole section or a single collection (see
`sections` and `overrides` in `config.example.yml`). Twelve fonts come with CineSets. Here's each one on a
collection it suits; the [preview](docs/preview.md#fonts) lists them all. Noto Sans comes along too, not as a
choice but to draw Greek, Cyrillic and Vietnamese letters the chosen font and Poppins don't have, and Noto Sans CJK,
downloaded the first time a poster needs it, draws Japanese, Chinese and Korean.

![Every font, each on a collection it suits](docs/images/style-fonts.jpg)

## Your own collections

The easiest way is the dashboard's Lists tab: paste an [MDBList](https://mdblist.com) list's address and CineSets
makes a collection from it, or adds it to one you have. Those go in `custom-collections.yml`, which updates never
touch.

To change the built-in catalogue itself, copy `collections.yml` to `my-collections.yml` (on Docker, put it in
`./config`), set `collections_file: my-collections.yml` in `config.yml` and change whatever you like. The top of
the file explains every field. A collection needs at least 8 matches in your library before it's made (fewer for
franchises and small lists), so streaming ones like Stan and regional ones like Korean Series only show up if you
have enough of their titles.

<details>
<summary><b>Examples</b></summary>

From a public mdblist list (swap in a real `user/slug`):

```yaml
  - key: m-heist
    group: bestof
    type: movie
    title: "Heist"
    subtitle: "Movies"
    accent: gold
    lists: [some-user/best-heist-movies]
```

A franchise from a fixed list of films. It needs `min` because there are only three. The last number on each film is
its TMDB id, the one in its themoviedb.org address, so it's found whatever your server calls it. It can be left
off: when there's no id, or nothing in your library has it, the title and year are matched instead.

```yaml
  - key: m-karatekid
    group: universes
    type: movie
    title: "The Karate\nKid"
    accent: red
    min: 2
    titles:
      - ["The Karate Kid", 1984, 1885]
      - ["The Karate Kid Part II", 1986, 8856]
      - ["The Karate Kid Part III", 1989, 10495]
```

</details>

## Docs

- [Setup guide](docs/setup.md): installing, each server's address and API key, Docker (and Unraid, TrueNAS SCALE and
  Synology), updating and uninstalling
- [Preview](docs/preview.md): every section and poster style
- [Dashboard tour](docs/screenshots.md): every tab of the dashboard, in pictures
- [Dashboard guide](docs/dashboard.md): signing in, [reaching it from another computer](docs/dashboard.md#reaching-it-from-another-computer)
  (Tailscale, Caddy, nginx, Docker) and keeping it running
- [How CineSets fits together](docs/architecture.md): the shared centre and the module each server gets

If CineSets is useful to you, you can [sponsor me on GitHub](https://github.com/sponsors/blurbery). Thank you.

## Contributing

Found a bug or got an idea? [Open an issue](https://github.com/blurbery/cinesets/issues/new/choose). PRs are
welcome too, just have a read of [CONTRIBUTING.md](CONTRIBUTING.md) first. Using AI is fine, but say so in the
PR.

Got a question, or just want to chat? Come and say hi on [Discord](https://discord.gg/3jcxk3vJ4X).

> [!CAUTION]
> Security problems go through [SECURITY.md](SECURITY.md), not public issues.

## Licence

[AGPL-3.0-or-later](LICENSE) with a few extra terms in [NOTICE](NOTICE): keep the "CineSets by blurbery"
credit, mark your changes if you share a modified version, and the licence doesn't cover the CineSets name or
logo. The poster fonts in `assets/fonts`, Noto Sans included, are under the SIL Open Font License, and so is Noto
Sans CJK, which is downloaded to your own server when a poster first needs it rather than shipped. Streaming logos
belong to their owners and are downloaded to your own server, not shipped with CineSets.
