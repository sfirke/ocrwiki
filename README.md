# ocrwiki

Self-hosted app that turns receipts and other household documents into a
git-backed wiki. Raw files are stored in git-lfs; the wiki is plain markdown in
a git repository you own.

## Quick start

```bash
docker build -t ocrwiki .
mkdir -p data && sudo chown 1000 data   # the container runs as UID 1000
cp .env.example .env                    # fill in SECRET_KEY and ANTHROPIC_API_KEY
docker run -d --name ocrwiki --env-file .env -p 8000:8000 -v ./data:/data ocrwiki
# wait a few seconds, then:
docker logs ocrwiki 2>&1 | grep "Setup token"
```

Open `http://localhost:8000/setup`, paste the token, and create your account.

Set `TZ` in `.env` (for example `TZ=America/Detroit`) so the assistant reads "today" in a
note as your local date; the container otherwise runs in UTC.

Session cookies are Secure, which browsers accept over plain http only from
`localhost` (and Safari not even there). To try it over plain http from another
machine, or in Safari, add `OCRWIKI_INSECURE_COOKIES=1` to `.env`; for real use,
serve it over TLS (see below).

Git's `safe.directory` is set to `*` in the image, so a volume owned by another
UID still works for git once it is writable by UID 1000.

Forgotten password: `docker exec -it ocrwiki ocrwiki reset-password <username>`.

## Behind a reverse proxy

Session cookies are marked Secure, so serve the app over TLS. With Caddy:

```
wiki.example.com {
    request_body { max_size 600MB }
    reverse_proxy localhost:8000
}
```

- Set a request body limit at the proxy. Multipart uploads are spooled to disk
  before the app's own cap of 200 MB per submission is applied.
- uvicorn only trusts `X-Forwarded-*` headers from `127.0.0.1` by default. If
  the proxy reaches the container from another address (for instance over a
  docker network), set `FORWARDED_ALLOW_IPS` to its IP or subnet; otherwise
  client addresses (used for login rate limiting) will be the proxy's.
- For a LAN-only trial over plain http, set `OCRWIKI_INSECURE_COOKIES=1`.

## Backup

The data directory is a git repository, so it is its own backup. Set
`DATA_REMOTE` to an SSH URL (for example `git@github.com:you/wiki.git`) and the
app pushes after each change. Use a deploy key, not an https URL with an
embedded token. Mount the key (mode 0600, readable by UID 1000) and a
`known_hosts` file, for instance one seeded with `ssh-keyscan github.com`:

```bash
docker run ... \
  -v ~/.ssh/ocrwiki_deploy:/home/ocrwiki/.ssh/id_ed25519:ro \
  -v ~/.ssh/ocrwiki_known_hosts:/home/ocrwiki/.ssh/known_hosts:ro ...
```

Pushes are best-effort: a failed push is reported and the next change pushes everything; it
never blocks ingesting. If the remote is on GitHub, set the LFS budget to $0
(so an overrun fails rather than bills) and avoid CI jobs that clone the data
repo, since each clone counts against LFS bandwidth.

## Configuration

See `.env.example` for every environment variable.
