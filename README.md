# Call Archive

A small FastAPI app with a client-facing archive browser and a separate admin upload portal. Supports ZIP uploads containing `.mp3` and `.ogg` files. Filename parsing supports names such as `20261213_222338.364+0530_in_+917355962399`.

## Important privacy and deployment notes

- These recordings may contain private conversations. Only upload recordings you are authorized to store and share. Keep the client password restricted to intended viewers.
- Admin and client access are password-protected. Set **both** `ADMIN_PASSWORD` and `CLIENT_PASSWORD` in Render. The admin password is not hardcoded in the source.
- The password mentioned in chat should be treated as exposed; choose a new strong admin password before deployment.
- The Render blueprint provisions a persistent disk at `/data`. Without persistent storage, uploaded audio and the SQLite database can be lost on redeploy/restart. The included disk is 10 GB; adjust it for your needs. Persistent disks may incur Render charges.
- For production, use a long random `SESSION_SECRET`. The Render blueprint generates one.
- OGG playback depends on the codec inside the OGG container and browser support. FFprobe is optional; if installed on the host it is used to read durations. Without it, duration displays as `—`.

## Run locally

```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

Set environment variables before starting:

```bash
# macOS/Linux
export ADMIN_PASSWORD='choose-a-strong-admin-password'
export CLIENT_PASSWORD='choose-a-separate-client-password'
export SESSION_SECRET='a-long-random-secret-string'

# Windows PowerShell
$env:ADMIN_PASSWORD='choose-a-strong-admin-password'
$env:CLIENT_PASSWORD='choose-a-separate-client-password'
$env:SESSION_SECRET='a-long-random-secret-string'
```

Then run:

```bash
uvicorn main:app --reload
```

- Main site: http://127.0.0.1:8000/
- Admin portal: http://127.0.0.1:8000/upload-portal

## Deploy to Render

1. Create a private GitHub repository and push this folder's contents.
2. In Render, choose **New → Blueprint** and select the repository (it will read `render.yaml`).
3. Set `ADMIN_PASSWORD` and `CLIENT_PASSWORD` as secret environment variables in the Render service settings. Use different strong passwords.
4. Deploy. The main site is `/`; the upload portal is `/upload-portal`.
5. Share the main URL and client password only with authorized viewers. Keep the upload URL and admin password private.

## Notes / current limits

- ZIP upload limit: 1 GB. Adjust the constant in `main.py` if your host and disk allow more.
- Only `.mp3` and `.ogg` files are imported; other files in the ZIP are ignored.
- ZIP paths are discarded; files are stored using generated safe names.
- The site lists newly uploaded archives on refresh. The refresh button reloads the archive list.
- Starred items are saved in each browser's local storage, so they are per-browser (not synced across devices).
- The app uses a persistent disk + SQLite by default. For multiple instances or heavier traffic, migrate to managed PostgreSQL and object storage such as Cloudflare R2.
- Plyr is loaded from its public CDN.
