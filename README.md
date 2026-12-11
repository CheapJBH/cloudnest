# Cloudnest

A self-hosted cloud drive. One Python file, SQLite, no PHP/MySQL/Node, no Docker required.

I wrote this because most self-hosted drives want a database server, a PHP runtime,
or a 2 GB Docker image before you can upload a file. Cloudnest runs on a 1-core VPS
with 512 MB RAM and keeps everything in a single SQLite file next to the code.

## What it does

- File manager: list and grid view, sort by name/time/size, search, breadcrumbs
- Upload with a queue and per-file progress, drag and drop
- Download, rename, move, delete
- Trash: restore, purge, empty
- Share links with optional password, expiry date and download limit
- Inline preview for images, video, audio, PDF and plain text
- Disk usage bar
- Optional external drives over WebDAV (Nextcloud, Cloudreve, anything else)

## Requirements

- Python 3.8 or newer, standard library only
- Any Linux/Unix, including small VPS and ARM boards

## Run

```sh
CLOUDNEST_ADMIN_PASSWORD=change-me python3 app.py
```

It listens on `0.0.0.0:5212`. If you don't set an admin password, one is generated
on first start and printed to stdout (and written to `.initial-admin-password`).

Recommended: put nginx or Caddy in front for TLS.

```nginx
location / {
    proxy_pass http://127.0.0.1:5212;
    proxy_set_header Host $host;
    client_max_body_size 0;
}
```

## Configuration

| variable | default | |
|---|---|---|
| `CLOUDNEST_PORT` | `5212` | listen port |
| `CLOUDNEST_ROOT` | `./files` | where uploaded files are stored |
| `CLOUDNEST_DB` | `./data.db` | SQLite database |
| `CLOUDNEST_TRASH` | `./trash` | deleted files go here first |
| `CLOUDNEST_ADMIN_USER` | `admin` | first user |
| `CLOUDNEST_ADMIN_PASSWORD` | random | see above |
| `CLOUDNEST_BASE_URL` | request host | used when building share links |
| `CLOUDNEST_EXTRA` | | JSON with external WebDAV drives |

External drives are read-only. Put them in `config.json` next to `app.py`, or pass
the same JSON through `CLOUDNEST_EXTRA`:

```json
{
  "nextcloud": {
    "name": "Nextcloud",
    "url": "http://127.0.0.1:8080/remote.php/dav/files/admin/",
    "user": "admin",
    "pass": "secret"
  }
}
```

## Data

Everything lives in three places: the file tree (`files/`), the SQLite database
(`data.db`) and `trash/`. Back up those three and you have a complete backup.
The `.secret` file signs login cookies and share passwords; keep it, or every
session is invalidated after a restore.

## Known limits

- Upload is a single request, no chunking. Fine for a few GB, not for 100 GB files.
- No server-side thumbnails. Images in grid view are loaded directly.
- External drives are read-only (browse and download, no upload).
- One admin user is created at first start. The users table exists, but there is
  no UI to add more.
- No email, no 2FA, no per-user quota.

## License

MIT
