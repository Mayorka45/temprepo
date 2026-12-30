# Install reçu × BeeSpace (about 10 minutes)

**Needs:** a Linux server (Ubuntu, Debian, RHEL…) or Windows 10/11, Docker 24+, 4 GB RAM, 6 GB disk.
No Docker yet? `curl -fsSL https://get.docker.com | sudo sh`

**Windows 10/11:** PowerShell **as Administrator**, in this folder. It installs WSL2 and Docker Desktop too, then does steps 2–3 below:

```powershell
powershell -ExecutionPolicy Bypass -File .\install-windows.ps1              # reachable from the network on port 4100
powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -LocalOnly   # BeeSpace/Tomcat on this same machine (safest)
```

Add `-AllowFrom <BeeSpace IP>` to open port 4100 to that IP only. If Windows must restart for WSL2, it asks, then carries on at the next sign-in.
Docker Desktop runs while this Windows account is signed in: after a reboot, sign in once (or set up automatic sign-in).
Then create the key (step 3). On Linux:

**1. Copy this folder to the server** (e.g. `/opt/recu`) and open a terminal in it.

**2. Run the installer:**

```bash
bash install.sh              # BeeSpace runs on this server, or calls through your HTTPS reverse proxy
bash install.sh --network    # BeeSpace calls from another machine directly (then allow TCP 4100 from its IP only)
```

It loads the images, creates `.env` with new secrets, starts everything and checks it. Ends with "Installed."

**3. Create BeeSpace's key:**

```bash
docker compose exec api node keys.mjs create "BeeSpace production"
```

It prints a key and a secret **once**: send both to BeeSpace's developer over a secure channel.

Done. Check any time: `curl http://127.0.0.1:4100/beespace/v1/health` → `{"ok":true,"db":true,"ocr":true}`

## Everyday

| | Command (in this folder) |
|---|---|
| Status | `docker compose ps` |
| Logs | `docker compose logs -f api` |
| Stop / start | `docker compose stop` / `docker compose up -d` |
| Keys | `docker compose exec api node keys.mjs list` · `… revoke <id>` |
| Update | put the new version's files here, then `bash install.sh` again (data and keys kept) |

It restarts by itself after a reboot. Keep `.env` safe and backed up: without it, the keys stop working.

HTTPS proxy, firewall, backups, Windows Server: `../2-after-install/API_INTEGRATION.md`, sections 2.6–2.10.
