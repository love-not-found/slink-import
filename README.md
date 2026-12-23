# slink-import

A small web UI that imports images from direct links (e.g. `https://i.postimg.cc/...`) into
[Slink](https://github.com/andrii-kryvoviaz/slink). One container can serve several Slink
instances. The server downloads each image and
uploads it to Slink through the external upload API, several at a time.

- Paste links (one per line), choose the account, Private/Public and an optional collection
- Upload to several Slink accounts by saving an API key for each
- Live progress per link, with the new Slink URL for each
- Failed links can be retried with one click or downloaded as `failed-links.txt`
- Links that were already imported are skipped (unless you tick "re-upload")
- Password protected; logs contain only one `OK`/`FAIL` line per image

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `SLINK_1_URL`, `SLINK_2_URL`, … | `SLINK_1_URL` required | Public address of each Slink instance, e.g. `https://i.hellish.dev`. Numbered from 1; reading stops at the first missing number. Also sent as the `Origin` header, which Slink requires. |
| `SLINK_<n>_API_KEY` | optional | Slink API key (Profile → API Keys) for instance `n`, shown as its built-in **Default** account. `SLINK_<n>_API_KEY_FILE` can point to a file instead. Leave empty to only use accounts added in the UI. |
| `SLINK_<n>_DEFAULT_COLLECTION` | `DEFAULT_COLLECTION` | Default collection ID or URL in the form for instance `n`. |
| `UI_PASSWORD` | required | Password for the web UI, shared by all instances. `UI_PASSWORD_FILE` also works. |
| `SESSION_SECRET` | random | Signs the login cookie. Set it (e.g. `openssl rand -hex 32`) to stay logged in across restarts. |
| `PORT` | `8080` | Port the server listens on. |
| `BASE_PATH` | `/import` | Path the UI is served under. Must match the nginx `location`. |
| `WORKERS` | `4` | Default number of parallel imports (changeable per import in the UI). |
| `MAX_WORKERS` | `16` | Upper limit for the per-import setting. |
| `DEFAULT_PUBLIC` | `false` | Default visibility in the form. |
| `DEFAULT_COLLECTION` | empty | Default collection for instances without their own. |
| `MAX_IMAGE_MB` | `50` | Images larger than this are rejected. |
| `PUID` / `PGID` | `10001` | User and group the app runs as. Set them to the owner of the data directory (`id -u` / `id -g` on the host) when using a bind mount. On startup the data directory is handed to this user. |
| `DATA_DIR` | `/data` | Each instance gets a subdirectory named after its host, holding `accounts.json` (saved API keys, mode 600), `collections.json` (saved collections), `jobs.json` (history) and `state*.json` (imported links per account) are stored. |

### Multiple Slink instances

The instance is picked from the `Host` header of each request, so `https://i.love404.io/import/`
talks to the instance whose `SLINK_<n>_URL` host is `i.love404.io`. Requests for any other host
get a 404 (`/healthz` answers for every host). Instances share nothing except the UI password:
accounts, collections, job history and imported links are kept separately in
`DATA_DIR/<host>/`, and you log in separately on each domain.

```yaml
SLINK_1_URL: https://i.love404.io
SLINK_1_API_KEY: sk_...
SLINK_2_URL: https://images.hellish.dev
SLINK_2_API_KEY: sk_...
```

Point the `/import/` location of every Slink site in nginx at the same container (see below).

### Accounts

**Upload as** picks the Slink account to upload with. Use **Manage accounts** to add an account
by name and API key; keys are stored on the server and are never sent back to the browser (only
a hint like `sk_…ab12`). Removing an account also removes its saved collections and its
imported-links record; images already in Slink are not touched.

Each account has its own record of imported links, so the same link can be imported once per
account.

### Collections

Collections are picked from a dropdown. Use **Manage** to save a collection under a name by
pasting its link (`/collection/<id>`) or ID once. Slink collections belong to one user, so each
saved collection is tied to the account it was saved for and only appears when that account is
selected. **Other link…** imports into an unsaved collection. Slink API keys can't list or create
collections, so create the collection in Slink first.

## Deploying with Portainer

The GitHub workflow publishes `ghcr.io/love-not-found/slink-import` (`latest` on every push to
`main`, plus a `sha-…` tag per commit) for amd64 and arm64.

1. Push to `main` and wait for the **Docker image** workflow to finish.
2. Make sure the package is public: GitHub → your profile → Packages → `slink-import` →
   Package settings → Change visibility. (If you keep it private, add `ghcr.io` as a registry in
   Portainer with a GitHub token that has `read:packages`.)
3. In Portainer: **Stacks → Add stack**, paste [`docker-compose.yml`](docker-compose.yml) into
   the web editor, and add the environment variables (at least `SLINK_1_URL` and `UI_PASSWORD`,
   ideally `SESSION_SECRET`, and optionally `SLINK_1_API_KEY` and `SLINK_2_*`).
4. Deploy. To update later, use **Pull and redeploy** on the stack.

The UI is then available at `http://<server>:<PORT>/import/`.

## nginx

Add this to the existing `server { ... }` block of each Slink site. Note that `/upload` is
already used by Slink itself, which is why the default path is `/import`.

```nginx
location /import/ {
    # No trailing slash after the port: the /import prefix is passed through unchanged
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    # Required: the Host header selects the Slink instance
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    client_max_body_size 5m;
}
```

Replace `127.0.0.1:8080` with the container's host and `PORT`. If you change `BASE_PATH`, change
the `location` to match. If nginx runs on the same machine, you can bind the port to localhost
only by changing the compose port mapping to `"127.0.0.1:${PORT:-8080}:${PORT:-8080}"`.

## Warming Slink's image cache

Slink generates the cached version of an image the first time it is shown, so the first visit to
a large collection is slow. [`scripts/warm-cache.py`](scripts/warm-cache.py) requests every
collection image once (4 at a time, backing off when Slink returns errors). It needs only
Python's standard library. Run it on the Slink host against the local port, passing the public
address as `--origin`:

```sh
SLINK_USER=me SLINK_PASSWORD=... python3 scripts/warm-cache.py \
  --base http://127.0.0.1:5949 --origin https://i.love404.io \
  --cache-dir ~/image-share-stack/slink-burner/cache   # optional: skip images already cached
```

`--collection <id or name>` (repeatable) limits it to some collections. Mount `/app/slink/cache`
as a volume, or the cache is lost whenever the container is recreated.

## Local development

```sh
nix develop
SLINK_1_URL=https://i.hellish.dev SLINK_1_API_KEY_FILE=api.secret UI_PASSWORD=dev \
  DATA_DIR=./data python -m app
# or: nix run . (with the same environment variables)
```

Then open <http://localhost:8080/import/>. Since routing is by host, test against `localhost` by
adding `SLINK_2_URL=http://localhost:8080`, or use `curl -H 'Host: i.hellish.dev' ...`.
