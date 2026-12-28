# NetNewsWire Theme Marketplace

An independent, community-run catalog of themes for
[NetNewsWire](https://netnewswire.com/). Browse the marketplace at
[dave-atx.github.io/nnw-theme-marketplace](https://dave-atx.github.io/nnw-theme-marketplace/)
or subscribe to its
[JSON Feed](https://dave-atx.github.io/nnw-theme-marketplace/feed.json) in
NetNewsWire.

This project is not affiliated with or endorsed by NetNewsWire. Listings are
not security reviews. Check a theme's source and author before installing it.

## How themes are listed

The catalog searches public, non-archived GitHub repositories with the
`netnewswire` or `netnewswire-theme` topic. A repository qualifies when its
latest stable release contains a valid `*.nnwtheme.zip` asset. The indexer
validates the archive and required `Info.plist`, `template.html`, and
`stylesheet.css` files before publishing a listing.

A repository that releases several themes can add an `nnw-marketplace.toml`
file to give each theme its own description and screenshot. Established
galleries that do not follow the release convention are declared in the same
TOML format under [`catalog/galleries/`](catalog/galleries). Curated entries use
the same package validation and can select either a release asset or a GitHub
tag archive. See the site's
[listing guide](https://dave-atx.github.io/nnw-theme-marketplace/get-listed/)
and [multi-theme guide](https://dave-atx.github.io/nnw-theme-marketplace/several-themes/)
for complete requirements and metadata rules.

Cards combine package metadata with GitHub repository details, stars, release
downloads, screenshots, and release dates. Lifetime download counts include
all valid release assets with the same stable `ThemeIdentifier`. GitHub does
not provide counts for tag archives, so those listings say that downloads are
unavailable.

## Local development

Requirements:

- [uv](https://docs.astral.sh/uv/)
- Python 3.14
- Hugo Extended 0.166.0 or newer
- `playwright-cli` with an installed Chromium browser for UI checks

Install the locked environment, refresh the catalog, and start Hugo:

```sh
uv sync --locked
uv run build-catalog
hugo server
```

Run the same checks used in CI:

```sh
uv run ruff check .
uv run ruff format --check .
uv run python -m unittest discover -s tests -v
hugo --minify --panicOnWarning
```

The JSON Feed and Trending tests shell out to Hugo and skip when it is not installed.

After changing Python, run Ruff before any other validation:

```sh
uv run ruff check --fix .
uv run ruff format .
```

Set `GITHUB_TOKEN` or `GH_TOKEN` when refreshing the catalog to avoid GitHub's
anonymous API limit. When GitHub CLI is installed and authenticated, the
indexer uses its token automatically.

`build-catalog` refuses to overwrite the catalog when far fewer themes qualify
than were last published, so a GitHub outage cannot publish a nearly empty
site. When listings genuinely went away, run it with `--allow-shrink` and commit
`data/themes.json`; scheduled builds then measure against that count.

## Download trends

GitHub reports lifetime asset downloads but not historical counts. The indexer
derives seven-day activity from daily snapshots in `.cache/download-history.json`.
Git ignores this file; GitHub Actions carries it between builds using a daily
cache key. Until a snapshot at least seven days old exists, themes carry no
trend and the Trending section stays hidden rather than showing an invented one.

Local catalogs usually lack that history too. To see the Trending section while
working on it, serve the site with sample weekly counts overlaid on the
committed catalog:

```sh
uv run preview-trending
```

Extra arguments pass through to `hugo server`, for example `--port 1314`.

The same file caches the immutable mapping from a release asset to the theme
identifiers it contains, so historical release assets are validated once
instead of on every scheduled build.

## Deployment

[`pages.yml`](.github/workflows/pages.yml) validates pull requests and deploys
the site to GitHub Pages after every push to `main`, every manual run, and on a
30-minute schedule. Scheduled builds refresh GitHub metadata and retain trend
history in the Actions cache without committing generated state.

See [`docs/architecture.md`](docs/architecture.md) for the data flow,
repository layout, trust boundaries, and maintenance notes.

## License

Licensed under the [Apache License 2.0](LICENSE).
