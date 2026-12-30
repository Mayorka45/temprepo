# reçu API: installation and integration

Version 1.1 · 2026-12-25 · for Munisys IT (sections 2–3) and BeeSpace developers (sections 4–8).

## 1. What it does

BeeSpace sends receipt photos to the reçu API. reçu reads each photo (OCR on the server), decides its expense-sheet
column (breakfast, lunch, dinner, hotel, parking, misc) and answers with one BeeSpace expense-sheet line per usable
receipt, plus the same lines as a ready-to-import CSV. Every receipt received is kept as a trace (image and result)
in reçu's database. Only callers holding an API key and its signing secret are served, and every request is signed.

```
BeeSpace server ──HTTPS──▶ reverse proxy ──▶ api :4100 ──▶ ocr :8000   (internal network only)
                                                 └───────▶ db  :5432   (internal network only)
```

---

## 2. Installation (Munisys IT)

### 2.1 What you receive

| Folder | What it is |
|---|---|
| `1-install/` | `INSTALL.md` (one page), `install.sh` (section 2.3 in one command), `recu-beespace-images.tar` (the 3 Docker images: `recu-beespace-api:1.0` ~250 MB, `recu-beespace-ocr:1.0` ~4.3 GB with PyTorch CPU and the models, `postgres:16-alpine`), `docker-compose.yml`, `.env.example` |
| `2-after-install/` | `CREDENTIALS_HANDOVER.md` (for BeeSpace's developers), this document, `examples/` (`java/RecuClient.java`, `python/recu_client.py`, `shell/recu-call.sh`, `shell/recu-call.ps1`), `postman/` (section 8), `phone/` (putting reçu on phones, separate from this API) |

### 2.2 Requirements

| | |
|---|---|
| OS | Linux x86-64 with Docker. Windows Server: through WSL2 or a Linux VM (2.9) |
| Software | Docker Engine 24+ with the Compose plugin (`docker compose version`) |
| CPU / RAM | 2 cores and 4 GB RAM minimum (4 cores: ~1.5 s per receipt) |
| Disk | 6 GB for the images, plus ~0.5 MB per stored receipt |
| Network | No internet access needed at run time: every model is inside the images |
| HTTPS | A reverse proxy with a certificate in front of the API (2.7). Network setups: 2.10 |

### 2.3 Install

**The quick way:** in `1-install/`, run `bash install.sh` (or `bash install.sh --network`, see 2.10). It does the
steps below: loads the images, creates `.env` with two new secrets (kept if it already exists), starts the stack
and checks its health. The manual steps, run in `1-install/`:

```bash
# 1. load the images (no registry needed)
docker load -i recu-beespace-images.tar

# 2. settings: copy the example, fill in the two secrets, protect the file
cp .env.example .env
chmod 600 .env
openssl rand -base64 32 | tr '+/' '-_' | tr -d '='     # run it twice: one value for each secret
nano .env                                              # paste them into POSTGRES_PASSWORD and MUNISYS_SIGNING_MASTER

grep -E "^(POSTGRES_PASSWORD|MUNISYS_SIGNING_MASTER)=." .env | cut -c1-30   # must print 2 lines, both filled
# every docker compose command needs this .env, in this folder, with both secrets; otherwise it stops with
# "required variable MUNISYS_SIGNING_MASTER is missing a value"

# 3. start (the first start takes ~1 minute while the OCR loads its models)
docker compose up -d
docker compose ps                                      # db, ocr, api: all "healthy"
curl http://127.0.0.1:4100/beespace/v1/health          # {"ok":true,"db":true,"ocr":true}
```

`.env` settings (all listed in `.env.example`):

| Setting | Required | Meaning |
|---|---|---|
| `POSTGRES_PASSWORD` | yes | Database password: letters, digits, `-` and `_` only (it goes into a connection URL) |
| `MUNISYS_SIGNING_MASTER` | yes | Master secret the signing secrets are derived from (32+ characters). Changing it invalidates every signing secret already given out |
| `API_BIND` | no (127.0.0.1) | Who can reach the API: `127.0.0.1` = this server only (BeeSpace on the same server, or the reverse proxy); `0.0.0.0` = other machines on the network (add a firewall rule). See 2.10 |
| `API_PORT` | no (4100) | Port the API is published on |
| `MUNISYS_MAX_IMAGES` | no (10) | Photos per request |
| `MUNISYS_MAX_IMAGE_MB` | no (8) | Size of one photo |
| `MUNISYS_RATE_PER_MINUTE` | no (30) | Requests per minute per API key |

What runs: `db` (PostgreSQL, data in the volume `dbdata`), `ocr` (the reader, internal port 8000), `api` (the API,
the only service published, on `${API_BIND}:${API_PORT}`, by default `127.0.0.1:4100`; images kept in the volume `receipts`). The database and the
OCR service are reachable only from the API, on the stack's internal network.

### 2.4 Start, stop, update

| Task | Command (in the folder holding `docker-compose.yml` and `.env`) |
|---|---|
| Start | `docker compose up -d` |
| Stop | `docker compose stop` (data kept) |
| Status | `docker compose ps` |
| Restart one service | `docker compose restart api` |
| Update to a new version | `docker load -i <new>.tar`, set the new tags in `docker-compose.yml`, then `docker compose up -d` |
| Remove the containers | `docker compose down` (volumes kept). `docker compose down -v` also **deletes all data** |

The containers restart by themselves after a crash or a server reboot (`restart: unless-stopped`), as long as the
Docker service starts at boot (`sudo systemctl enable docker`).

### 2.5 Logs

```bash
docker compose logs -f api      # one line per request: time, method, path, status, duration, key prefix
docker compose logs -f ocr      # the OCR service
```

Logs never contain images, request bodies, keys or secrets: only the first 10 characters of the key (`bsk_Uv_pND`).

### 2.6 Backup and restore

```bash
# backup: the database (keys and trace) and the receipt images
docker compose exec -T db pg_dump -U beespace beespace > recu-db-$(date +%F).sql
docker compose run --rm --no-deps -v "$PWD:/backup" --entrypoint tar api czf /backup/recu-receipts-$(date +%F).tgz -C /data receipts

# restore (on a fresh install, before giving out new keys)
docker compose exec -T db psql -U beespace -d beespace < recu-db-YYYY-MM-DD.sql
docker compose run --rm --no-deps -v "$PWD:/backup" --entrypoint tar api xzf /backup/recu-receipts-YYYY-MM-DD.tgz -C /data
```

Keep `.env` with the backups (without `MUNISYS_SIGNING_MASTER`, the restored keys' signing secrets no longer
match). Receipts can contain personal data: set a retention period with your data-protection rules.

### 2.7 HTTPS

The API speaks plain HTTP on `127.0.0.1:4100`; your reverse proxy adds HTTPS. nginx example:

```nginx
server {
    listen 443 ssl;
    server_name recu.munisys.example;                  # your name

    ssl_certificate     /etc/ssl/certs/recu.pem;
    ssl_certificate_key /etc/ssl/private/recu.key;

    location /beespace/ {
        proxy_pass http://127.0.0.1:4100;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        client_max_body_size 120m;                     # 10 photos of 8 MB, base64 or multipart
        proxy_read_timeout 300s;                       # a batch of 10 receipts takes up to ~30 s
        # recommended: only BeeSpace's servers
        # allow <BeeSpace IP>; deny all;
    }
}
```

### 2.8 Fresh Linux server, start to finish (Ubuntu 22.04 / 24.04)

```bash
# Docker (official repository)
curl -fsSL https://get.docker.com | sudo sh
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER" && newgrp docker

# the package (copied with scp, a USB key, or a file share)
mkdir -p /opt/recu && cd /opt/recu
#   -> put recu-beespace-images.tar, docker-compose.yml, .env.example here
docker load -i recu-beespace-images.tar
cp .env.example .env && chmod 600 .env
sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=')|" .env
sed -i "s|^MUNISYS_SIGNING_MASTER=.*|MUNISYS_SIGNING_MASTER=$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=')|" .env
docker compose up -d
docker compose ps
curl http://127.0.0.1:4100/beespace/v1/health

# BeeSpace's credentials (section 3)
docker compose exec api node keys.mjs create "BeeSpace production"

# HTTPS (nginx + a certificate; Let's Encrypt shown, or use your company certificate)
sudo apt-get install -y nginx certbot python3-certbot-nginx
#   -> put the server block of 2.7 in /etc/nginx/sites-available/recu, then:
sudo ln -s /etc/nginx/sites-available/recu /etc/nginx/sites-enabled/ && sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d recu.munisys.example
```

On RHEL / Rocky / Alma, the same, with `dnf` instead of `apt-get` for nginx, and the firewall opened for HTTPS:
`sudo firewall-cmd --permanent --add-service=https && sudo firewall-cmd --reload`.

### 2.9 Windows Server

The images are Linux images: they run on Windows Server through Linux, never as Windows containers.

| Option | How | Notes |
|---|---|---|
| **WSL2** (Windows Server 2022 / 2025) | `wsl --install -d Ubuntu`, then inside Ubuntu: everything in 2.8 | The simplest. Make WSL start at boot (a scheduled task running `wsl -d Ubuntu -u root service docker start`), and forward the port to WSL or run the reverse proxy inside Ubuntu |
| **Linux VM** (Hyper-V, VMware) | An Ubuntu VM, then 2.8 inside it | Closest to a normal Linux server; recommended for production |
| Docker Desktop | Not for servers | Its licence requires a paid subscription in companies over 250 employees, and it is designed for workstations |

In every case, the commands of sections 2–3 are run **inside Linux** (the WSL2 Ubuntu shell or the VM).

### 2.10 Network access

Only the API is ever published; the database and the OCR service stay on the stack's internal network in every
setup. Where BeeSpace runs decides one setting, `API_BIND` in `.env`:

| Setup | `API_BIND` | BeeSpace calls | What else |
|---|---|---|---|
| **A. Same server**: BeeSpace runs on this server | `127.0.0.1` (default) | `http://127.0.0.1:4100/beespace/v1` | Nothing: the API is unreachable from the network |
| **B. Behind your reverse proxy**, with HTTPS (recommended when BeeSpace is elsewhere) | `127.0.0.1` (default) | `https://recu.munisys.example/beespace/v1` | A proxy rule on this server forwarding to `127.0.0.1:4100` (below), and port 443 open to BeeSpace |
| **C. Another machine, no proxy** | `0.0.0.0` (or this server's own LAN IP) | `http://SERVER_IP:4100/beespace/v1` | A firewall rule allowing only the BeeSpace machine (below). Plain HTTP: requests are signed, but not encrypted |

After changing `API_BIND`: `docker compose up -d` (only the `api` container is recreated; data is kept).
`docker compose ps` then shows `127.0.0.1:4100->4100/tcp` or `0.0.0.0:4100->4100/tcp`.

**What to ask your network team** (setup C): *"Allow inbound TCP 4100 on the reçu server only from the BeeSpace
machine's IP."* (Setup B: the same sentence with TCP 443.)

#### Firewall, setup C (replace `10.0.0.20` with the BeeSpace machine's IP)

Linux. Docker writes its own iptables rules for published ports, **before** ufw/firewalld: a ufw rule alone does
not restrict them. Filter in Docker's `DOCKER-USER` chain instead (4100 here is the container's port, whatever
`API_PORT` is):

```bash
sudo iptables -I DOCKER-USER -p tcp -m conntrack --ctorigdstport 4100 --ctdir ORIGINAL ! -s 10.0.0.20 -j DROP
sudo apt-get install -y iptables-persistent && sudo netfilter-persistent save     # keep it after a reboot
sudo iptables -L DOCKER-USER -n                                                     # check
```

If the server also uses ufw for its other ports, the matching rule (documents the intent; on its own it does not
cover Docker's port):

```bash
sudo ufw allow from 10.0.0.20 to any port 4100 proto tcp
```

Windows (Docker in WSL2 or Docker Desktop: the rule is on the Windows host), in PowerShell as administrator:

```powershell
New-NetFirewallRule -DisplayName "reçu API from BeeSpace" -Direction Inbound -Protocol TCP -LocalPort 4100 `
  -RemoteAddress 10.0.0.20 -Action Allow -Profile Domain,Private
Get-NetFirewallRule -DisplayName "reçu API from BeeSpace" | Get-NetFirewallAddressFilter      # check
```

Docker Desktop may also have added its own broad "Docker Desktop Backend" allow rules (any port). On a server,
review them: `Get-NetFirewallRule -DisplayName "Docker Desktop Backend"`.

#### Reverse proxy, setup B

nginx: the server block of 2.7 (HTTPS on 443, `proxy_pass http://127.0.0.1:4100`, `client_max_body_size 120m`,
`proxy_read_timeout 300s`, and `allow <BeeSpace IP>; deny all;` to accept only BeeSpace).

IIS works the same way: install **URL Rewrite** and **Application Request Routing**, enable the proxy in ARR, add a
reverse-proxy rule for `beespace/(.*)` to `http://127.0.0.1:4100/beespace/{R:1}` on the HTTPS site, and raise the
upload limit (Request Filtering, `maxAllowedContentLength` = `125829120`, i.e. 120 MB; the default 30 MB is too
small for 10 photos). The proxy must forward the body unchanged: the signature covers its exact bytes.

#### Test from another machine

From the BeeSpace machine (or any machine allowed by the firewall):

```bash
curl http://SERVER_IP:4100/beespace/v1/health                 # setup C
curl https://recu.munisys.example/beespace/v1/health          # setup B
# expected: {"ok":true,"db":true,"ocr":true}
```

Windows: `curl.exe` instead of `curl` (or `Invoke-RestMethod`). No answer: check `API_BIND`, `docker compose ps`,
then the firewall. Then one signed call (section 8 Postman, or `examples/`) with `RECU_API` set to that address.

---

## 3. Keys (Munisys IT)

Each caller gets two credentials:

| | API key (`bsk_…`) | Signing secret (`bss_…`) |
|---|---|---|
| Says | **who** is calling | **proves** it is really them |
| Sent with each request | Yes, in `X-API-Key` | **Never**: it only computes the signature |
| Stored by reçu | Its SHA-256 fingerprint only | Not stored: recomputed from `MUNISYS_SIGNING_MASTER` and the key's id |
| Alone | Useless without the secret | Useless without the key |

Format: `bsk_` / `bss_` followed by 43 characters (256 bits, impossible to guess).

| Task | Command (in the folder holding `docker-compose.yml`) |
|---|---|
| **Create** | `docker compose exec api node keys.mjs create "BeeSpace production"` |
| **List** | `docker compose exec api node keys.mjs list` (prefix, name, created, last used, revoked) |
| **Revoke** | `docker compose exec api node keys.mjs revoke <id>`: refused from the next request on, nothing to restart |
| **Rotate** | Create a new key, give it to BeeSpace, wait until their calls use it (`list` shows its "last used"), then revoke the old one |

`create` prints the key and its secret **once**:

```
Key #1 for "BeeSpace production":

  API key:        bsk_…
  Signing secret: bss_…
```

Send both to BeeSpace over a secure channel (not plain email or chat). One key per calling system and environment
(production, test). A key opens one door only: `POST /receipts`. It gives no access to reçu's users or expenses.

---

## 4. Signature (BeeSpace developers)

Every `POST /receipts` is signed with the signing secret. reçu recomputes the signature on the bytes it receives and
compares, so the signature proves the request comes from the holder of the secret, that its body was not changed,
and (with the timestamp) that it is recent.

### Step by step

1. Build the request body **once**, as bytes (JSON or multipart, 5.1). These exact bytes are signed **and** sent:
   never let an HTTP library rebuild or re-serialise the body after signing.
2. Take the current time in Unix seconds, as text: `ts = "1798200000"`.
3. Build the signed bytes: `ts` + `.` + body bytes.
4. Compute HMAC-SHA256 of those bytes, with the signing secret (the whole `bss_…` text, UTF-8) as the key.
5. Write it as lowercase hex: 64 characters.
6. Send `X-API-Key: <key>`, `X-Timestamp: <ts>`, `X-Signature: v1=<hex>` (`v1` = scheme version).

reçu checks, in this order: the key (known, not revoked) → both signature headers present → the timestamp within
**5 minutes** of its clock → the signature matches → the signature never accepted before. Any failure: `401`, and
nothing is read or stored. So: keep your server clock on NTP, and sign every request again, **retries included**.

### Shared test value

Check your code against these values before calling the server. Node, Python, OpenSSL and the Java template all
produce this exact signature:

| | |
|---|---|
| Signing secret | `bss_EXAMPLE_ONLY_do_not_use_9f2c4e7a1b3d5f60` |
| Timestamp | `1798200000` |
| Body (exact bytes) | `{"employee_ref":"EMP-042","images":[{"filename":"lunch.jpg","content":"/9j/4AAQSkZJRgABAQ"}]}` |
| Signed bytes | `1798200000.{"employee_ref":"EMP-042",…}` (timestamp, a dot, the body) |
| Expected `X-Signature` | `v1=eb1fe66b44afc002421d85d2967c748ad734b7e2253a4efcb98b64ce8267dc29` |

```bash
java examples/java/RecuClient.java --self-test       # prints PASS when the Java code matches
printf '%s.%s' 1798200000 '{"employee_ref":"EMP-042","images":[{"filename":"lunch.jpg","content":"/9j/4AAQSkZJRgABAQ"}]}' \
  | openssl dgst -sha256 -hmac 'bss_EXAMPLE_ONLY_do_not_use_9f2c4e7a1b3d5f60'
```

---

## 5. Request and response

Base URL: `https://<server given by Munisys IT>/beespace/v1`

### 5.1 `POST /receipts`

Headers: `X-API-Key`, `X-Timestamp`, `X-Signature` (section 4) and a `Content-Type` of one of the two forms:

**multipart/form-data** (used by the Java template)

| Part | Required | Meaning |
|---|---|---|
| `images` (file, repeated) | yes | One file part per photo, in order: JPEG, PNG or WebP, 8 MB at most each |
| `employee_ref` (text) | no | Whose receipts these are, in your terms (up to 100 characters) |

**application/json** (used by the Python template and Postman)

```json
{ "employee_ref": "EMP-042",
  "images": [ { "filename": "lunch.jpg", "content": "<base64, or data:image/jpeg;base64,…>" } ] }
```

Either way: 1 to 10 photos per call; the type is checked from the file's content, not its name. One receipt per
photo, flat and readable; a long side of 1200–2400 px gives the best results. Allow ~2 s per photo (they are read
one after another), so use a client timeout of at least 120 s.

### 5.2 Answer `200`

A real answer (one breakfast receipt, one receipt without a date):

```json
{
  "batch_id": "82d7127f-fc9a-4bbb-9d39-6066fb1a915d",
  "csv": "date;petit_dejeuner;dejeuner;diner;hotel;parking;divers;km;code_client;code_projet;id_opportunite;commentaire\r\n2026-11-04;51.00;;;;;;;;;;\r\n",
  "receipts": [
    {
      "position": 0,
      "receipt_id": 20,
      "filename": "amoud.jpg",
      "status": "ok",
      "problems": [],
      "missing": [],
      "row": { "date": "2026-11-04", "petit_dejeuner": "51.00", "dejeuner": "", "diner": "", "hotel": "",
               "parking": "", "divers": "", "commentaire": "" },
      "extracted": { "merchant": "Amoud", "date": "04/11/2026", "time": "09:00", "receipt_no": "2371754-3",
                     "total": 51, "currency": "MAD", "category": "Breakfast", "column": "P. déj" }
    },
    {
      "position": 1,
      "receipt_id": 21,
      "filename": "caribou-no-date.jpg",
      "status": "incomplete",
      "problems": [ "No date is printed on the receipt (or it is unreadable): ask for it.",
                    "A meal, but the time isn't printed: ask whether it was breakfast, lunch or dinner." ],
      "missing": [ "date", "column" ],
      "row": null,
      "extracted": { "merchant": "coro W", "date": null, "time": null, "receipt_no": null,
                     "total": 105, "currency": "MAD", "category": "Meal", "column": null }
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `batch_id` | This call in reçu's trace: keep it with your records |
| `csv` | The BeeSpace import file: one line per receipt that has a `row` (`ok`, `needs_review`, and `incomplete` with only the date missing), in the order sent |
| `receipts[]` | One entry per photo sent, same order |
| `.position` | Index of the photo in your request (0-based) |
| `.receipt_id` | reçu's trace id (null when the file was not an image) |
| `.status` | `ok`, `needs_review`, `incomplete` or `failed` (below) |
| `.problems` | Why it needs review, is incomplete or failed: plain sentences to show the employee |
| `.missing` | For `incomplete`: what to ask for, `date` and/or `column` |
| `.row` | The BeeSpace line, amounts as text (`"51.00"`, `""` when empty). `date` is `""` when the date is missing. null when there is no line: `failed`, or `incomplete` with the column missing |
| `.extracted` | What was read on the receipt (the total is there even when `incomplete`) |

### 5.3 Statuses

| `status` | Meaning | In `csv`? | What BeeSpace does |
|---|---|---|---|
| `ok` | Every field read with confidence | yes | Import |
| `needs_review` | A line was made, but a field should be checked (see `problems`) | yes | Import, and ask the employee to confirm |
| `incomplete` | The receipt was read and its total found, but the **date** and/or the **column** are not on it or unreadable (see `missing`) | **only the date missing:** yes, with an empty date cell. **Column missing:** no (`row` is null) | Ask the employee only for what is missing: the date for the line, or the column (total in `extracted.total`) |
| `failed` | Nothing usable: not an image, unreadable, no total, or not in MAD | no | Ask for a better photo, or manual entry |

### 5.4 CSV format

The same format as reçu's own BeeSpace export:

- columns `date;petit_dejeuner;dejeuner;diner;hotel;parking;divers;km;code_client;code_projet;id_opportunite;commentaire`
- `;` separator, UTF-8 without BOM, CRLF line endings, one line per receipt (BeeSpace adds lines up itself)
- `date` as `yyyy-MM-dd`; amounts in MAD with 2 decimals and a `.`; an empty cell instead of 0
- each line has its amount in one column only; `km`, `code_client`, `code_projet`, `id_opportunite` stay empty
- a `divers` line says what it was in `commentaire` (`ONCF`, `Taxi - Petit taxi`); cells with `;` or `"` are quoted

`POST /receipts?format=csv` returns the CSV alone (`text/csv; charset=utf-8`), the batch id in `X-Batch-Id`.

### 5.5 `GET /health`

No key. `200 {"ok":true,"db":true,"ocr":true}`, or `503` with what is down. For monitoring.

---

## 6. Errors and scenarios

Every refusal answers `{"error": "<message>"}`. A photo that can't be used is **not** a refusal: the call answers
`200` and that receipt is `failed` or `incomplete`.

| Case | Status | Message | Reproduce |
|---|---|---|---|
| Normal call | `200` | (the answer of 5.2) | `java RecuClient.java receipt.jpg` · `./recu-call.sh valid receipt.jpg` |
| No API key | `401` | `Missing or invalid API key.` | `java RecuClient.java --demo no-key receipt.jpg` · `./recu-call.sh no-key receipt.jpg` |
| Unknown or malformed key | `401` | `Missing or invalid API key.` | `--demo bad-key` · `./recu-call.sh unknown-key …` / `malformed-key …` |
| Revoked key | `401` | `Missing or invalid API key.` | `RECU_REVOKED_KEY=bsk_… ./recu-call.sh revoked-key receipt.jpg` |
| No signature | `401` | `Missing request signature.` | `./recu-call.sh no-signature receipt.jpg` |
| Wrong secret | `401` | `Invalid request signature.` | `--demo wrong-secret` · `./recu-call.sh wrong-secret …` |
| Body changed after signing | `401` | `Invalid request signature.` | `./recu-call.sh tampered receipt.jpg` |
| Timestamp over 5 min off | `401` | `The request signature has expired: sign with the current time.` | `--demo expired` · `./recu-call.sh expired …` |
| Same signed request twice | `200` then `401` | `This signed request was already used.` | `--demo replay` · `./recu-call.sh replay …` |
| More than 10 photos | `400` | `10 images per call at most.` | `java RecuClient.java` with 11 files |
| No photo | `400` | `Send at least one image.` | an empty `images` |
| Photo over 8 MB | `200`, receipt `failed` | `The image is larger than 8 MB.` | a 9 MB file |
| Not JPEG / PNG / WebP | `200`, receipt `failed` | `Only JPEG, PNG and WebP images are accepted.` | a `.gif` |
| Whole request too large | `413` | `The request is too big.` | over ~81 MB (multipart) or ~108 MB (JSON) with the default limits |
| Other content type | `415` | `Send the receipts as application/json or multipart/form-data.` | `Content-Type: text/plain` |
| Over 30 calls a minute | `429` | `Too many requests: 30 per minute at most.` (+ `Retry-After` header) | 31 quick calls |
| OCR service down | `503` | `The OCR service is unreachable. … try again later.` | `docker compose stop ocr` (server side) |
| Unexpected error | `500` | `Something went wrong on the server.` | — (report the time and `batch_id` to Munisys IT) |

`--demo` and the error scenarios of `recu-call.sh` exist for testing only.

---

## 7. Code templates

All in `examples/`, reading `RECU_API`, `RECU_API_KEY` and `RECU_SIGNING_SECRET` from the environment:

```bash
export RECU_API=https://recu.munisys.example/beespace/v1
export RECU_API_KEY=bsk_…
export RECU_SIGNING_SECRET=bss_…
```

| Template | Run | Notes |
|---|---|---|
| **Java 11+** `java/RecuClient.java` (main) | `java RecuClient.java receipt1.jpg receipt2.jpg --employee EMP-042` | No library (`HttpClient`, `javax.crypto.Mac`, built-in JSON reader). Sends **multipart**. `--self-test` checks the signature against 4; `--demo <case>` shows each refusal. Commented for a Java developer new to the API |
| **Python 3.8+** `python/recu_client.py` | `python recu_client.py receipt.jpg --employee EMP-042 [--json]` | Standard library only. Sends JSON. `send_receipts(paths, employee_ref)` to use as a module |
| **bash** `shell/recu-call.sh` | `./recu-call.sh <scenario> receipt.jpg` | curl + openssl; every scenario of section 6 |
| **PowerShell** `shell/recu-call.ps1` | `.\recu-call.ps1 -Scenario <scenario> -Image .\receipt.jpg` | Windows, same scenarios |

The core, in Java (from `RecuClient.java`):

```java
byte[] body = multipartBody(files, employee, boundary);                  // 1. the body, built once
String ts = String.valueOf(System.currentTimeMillis() / 1000);           // 2. Unix seconds
Mac mac = Mac.getInstance("HmacSHA256");                                 // 3-5. hex(HMAC-SHA256(secret, ts + "." + body))
mac.init(new SecretKeySpec(secret.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
mac.update((ts + ".").getBytes(StandardCharsets.UTF_8));
String sig = hex(mac.doFinal(body));
HttpRequest req = HttpRequest.newBuilder(URI.create(api + "/receipts"))  // 6. send those same bytes
    .header("Content-Type", "multipart/form-data; boundary=" + boundary)
    .header("X-API-Key", key).header("X-Timestamp", ts).header("X-Signature", "v1=" + sig)
    .POST(HttpRequest.BodyPublishers.ofByteArray(body)).build();
```

And in bash (the valid call):

```bash
printf '{"employee_ref":"EMP-042","images":[{"filename":"receipt.jpg","content":"%s"}]}' \
  "$(base64 < receipt.jpg | tr -d '\n\r')" > body.json                  # the body, written once (a file: photos are large)
TS=$(date +%s)
SIG=$( { printf '%s.' "$TS"; cat body.json; } | openssl dgst -sha256 -hmac "$RECU_SIGNING_SECRET" | sed 's/^.*= //' )
curl -sS "$RECU_API/receipts" -H "Content-Type: application/json" -H "X-API-Key: $RECU_API_KEY" \
  -H "X-Timestamp: $TS" -H "X-Signature: v1=$SIG" --data-binary @body.json
```

---

## 8. Postman

Postman computes the signature in a pre-request script (with the `crypto-js` library built into Postman), so a
request can't be pasted as a plain cURL line: the signature changes on every send. Use the files in `postman/`.

**The ready call** (one request):

1. **Import** `postman/recu-send-receipt.postman_collection.json`.
2. Open the collection → **Variables**: set `base_url` (`https://<server>/beespace/v1`), `api_key`, `signing_secret`.
3. Open **Send a receipt to reçu** → **Send**: `200` with the receipt's line. The **Visualize** tab shows it as a table;
   **Scripts → Pre-request** shows the signing code.

**The full collection** (13 requests, 38 checks: the valid call, every key and signature refusal, the CSV):

1. **Import** `postman/recu-beespace.postman_collection.json` and `postman/recu-beespace.postman_environment.json`.
2. Fill the environment (`base_url`, `api_key`, `signing_secret`, and `revoked_api_key`: a key Munisys has revoked,
   for request A5) and select it (top right).
3. **Run** the collection: every request checks its own answer.

To send your own photo, replace the collection variable `receipt_base64` with its base64 (`base64 -w0 photo.jpg`).

---

## 9. Support

reçu: **Abdallah Razid**, **abdallahrazid@gmail.com**.

When reporting a problem, give the time of the call, the `batch_id` (if any) and the HTTP status. Never send the API
key or the signing secret.
