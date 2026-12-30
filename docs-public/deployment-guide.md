# Deployment Guide (Staging & Production)

This guide covers deploying the **Agentic Software Engineering Teammate** on a single Linux VM using `docker-compose.prod.yml`, Caddy (automatic HTTPS), least-privilege PostgreSQL roles, encrypted off-host backups, and Grafana Alloy observability.

> [!NOTE]
> All hostnames, domains, and account names in this document are placeholders. Never commit real secrets, `.env` files, `.pem` keys, or private repository names.

---

## 1. Provider-Neutral VM Requirements

- **OS:** Ubuntu 24.04 LTS (or Debian 12) x86_64
- **Compute & Memory:** 4 vCPU, 8 GB RAM minimum (accommodates API, Web, Celery worker + beat, Postgres, Redis, Caddy, Alloy, and up to `SANDBOX_MAX_CONCURRENT=2` 1 GB sandboxes)
- **Disk:** 50 GB+ SSD (`/var/lib/docker` + `/opt/agentic`)
- **Networking:** Public IPv4/IPv6 with TCP ports `80` and `443` reachable for Caddy ACME HTTPS

---

## 2. DNS & Firewall

1. **DNS:** Create an `A` (and optional `AAAA`) record pointing `staging.example.com` to your VM's public IP.
2. **Firewall (`ufw`):** Allow SSH (key-only), HTTP (`80`), and HTTPS (`443`), and deny everything else inbound:
   ```bash
   sudo ufw default deny incoming
   sudo ufw default allow outgoing
   sudo ufw allow OpenSSH
   sudo ufw allow 80/tcp
   sudo ufw allow 443/tcp
   sudo ufw enable
   ```

---

## 3. Server Hardening Checklist

- [ ] **SSH keys only:** Disable password authentication (`PasswordAuthentication no`, `PermitRootLogin prohibit-password`) in `/etc/ssh/sshd_config` and reload `sshd`.
- [ ] **UFW enabled:** Only `22/tcp`, `80/tcp`, `443/tcp` open inbound.
- [ ] **Fail2ban:** Install and enable `fail2ban` for `sshd`.
- [ ] **Unattended upgrades:** Enable `unattended-upgrades` for automatic security patches.
- [ ] **Official Docker repository:** Install `docker-ce`, `docker-ce-cli`, `containerd.io`, and `docker-compose-plugin` from Docker's official APT repository (not distro snap/unofficial packages).
- [ ] **Least-privilege host directories:**
  ```bash
  sudo mkdir -p /opt/agentic/secrets /opt/agentic/env /opt/agentic/app
  sudo chmod 700 /opt/agentic/secrets /opt/agentic/env
  ```

---

## 4. Secrets & Non-Secret Environment Setup

Place secret files under `/opt/agentic/secrets/` with `chmod 600` (root-owned) and non-secret configuration in `/opt/agentic/env/staging.env` (`chmod 600`). `scripts/ops/check-secrets.sh` refuses to start the stack if any permission is wider than `600`/`700`.

| Secret File (`/opt/agentic/secrets/...`) | Purpose |
|---|---|
| `github-app.pem` | GitHub App RS256 private key for short-lived installation JWTs |
| `postgres_migrator_password` | Password for `agentic_migrator` (DDL migrations only) |
| `postgres_app_password` | Password for `agentic_app` (DML only; `INSERT, SELECT` on `audit_log`) |
| `redis_password` | `requirepass` credential for internal Redis |
| `groq_api_key` | Hosted Groq API key used exclusively by `LLMRouter` |
| `github_app_client_secret` | GitHub App OAuth client secret for PKCE login exchange |
| `github_webhook_secret` | HMAC-SHA256 secret verifying `X-Hub-Signature-256` webhooks |
| `state_signing_secret` | HMAC secret signing single-use GitHub install `state` tokens |
| `sandbox_api_token` | Bearer token authenticating `agent-worker` -> `sandbox-manager` |
| `metrics_token` | Bearer token protecting internal `/metrics` scrapes |
| `grafana_cloud_api_key` | Grafana Cloud token for Alloy log/metric shipping |
| `eval_service_token` | *(Staging only)* Bearer token for `EVAL_ALLOWED_REPOS`; leave empty/unset in production |

Also set `AGE_PUBLIC_KEY` (public key only, non-secret) and `BACKUP_BUCKET` in `/opt/agentic/env/staging.env` for encrypted backups.

---

## 5. Staging GitHub App Settings (Placeholders)

Configure a dedicated **Staging GitHub App** with least-privilege permissions:
- **Homepage URL:** `https://staging.example.com`
- **User authorization callback URL:** `https://staging.example.com/api/v1/auth/github/callback`
- **Setup URL (post-install):** `https://staging.example.com/api/v1/github/callback`
- **Webhook URL:** `https://staging.example.com/api/v1/webhooks/github`
- **Webhook events:** `Issues`, `Issue comments`, `Pull requests`, `Installation`, `Installation repositories`
- **Repository permissions:**
  - `Metadata`: Read-only
  - `Issues`: Read-only
  - `Contents`: Read & write *(only when `GITHUB_WRITE_ENABLED=true`; keep Read-only before Phase 7 testing)*
  - `Pull requests`: Read & write *(only for draft PR creation)*
- **Invite allowlist:** Set `ALLOWED_GITHUB_LOGINS=<comma-separated-github-usernames>` in `staging.env`.

---

## 6. Step-by-Step Staging Deployment

1. Clone the repository into `/opt/agentic/app` and build the sandbox images:
   ```bash
   cd /opt/agentic/app
   docker build -t agentic-sandbox-python:local -f infra/docker/sandbox-python.Dockerfile .
   docker build -t agentic-sandbox-checkout:local -f infra/docker/sandbox-checkout.Dockerfile .
   ```
2. Populate `/opt/agentic/secrets/*` and `/opt/agentic/env/staging.env` (`chmod 600`).
3. Run the deployment script (checks secret permissions, builds images, runs one-shot `migrate`, starts services, and runs `smoke-staging.sh`):
   ```bash
   sudo /opt/agentic/app/scripts/ops/deploy.sh
   ```
4. Verify least-privilege Postgres roles were applied (`infra/postgres/init-roles.sql`) on initial database creation.

---

## 7. Backups & Restore Drill

- **What is backed up:** PostgreSQL (`pg_dump -Fc`), SHA-256 checksummed, encrypted with `age` (`AGE_PUBLIC_KEY`), and uploaded via `rclone` (`7 daily`, `4 weekly` retention), pinging `HEALTHCHECKS_PING_URL` on success or `/fail` on error.
- **What is NOT backed up:** Redis state (transient Celery queue, rate-limit counters, PKCE/install states, SSE pubsub) and ephemeral sandbox containers/volumes (re-created from GitHub `base_sha` on retry/re-run). PostgreSQL holds all durable task, checkpoint, artifact, approval, and audit state.
- **Schedule backups** with systemd:
  ```bash
  sudo cp /opt/agentic/app/infra/systemd/agentic-backup.* /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable --now agentic-backup.timer
  ```
- **Restore drill (scratch database):**
  ```bash
  sudo /opt/agentic/app/scripts/ops/restore.sh \
    remote:agentic-backups/daily/<backup>.dump.age \
    /root/age-identity.txt \
    agentic_restore_drill
  ```
  Verify the printed row counts for `users`, `tasks`, and `audit_log`, then drop `agentic_restore_drill`.

---

## 8. Monitoring & Uptime Checks

- **Internal metrics & logs:** `alloy` scrapes `api:8000/metrics` and `agent-worker:9101/metrics` using `metrics_token` and ships container logs to Grafana Cloud.
- **Dashboard & alerts:** Import `infra/observability/grafana-dashboard.json` and load `infra/observability/prometheus-alerts.yml` (alerts for stuck runs, dead letters, failed PR creation, stale backups, high 5xx rate, and daily token quota near limit).
- **External uptime check:** Configure your uptime monitor against `https://staging.example.com/health` (returns only minimal `{"status":"ok"}` with no DB/Redis/secret details).

---

## 9. Operations: Deploy, Rollback, Maintenance & Kill Switch

- **Deploy:** `sudo /opt/agentic/app/scripts/ops/deploy.sh`
- **Rollback:** `sudo /opt/agentic/app/scripts/ops/rollback.sh <previous-image-tag>`
- **Maintenance mode (pause new tasks while keeping active/idempotent requests working):**
  ```bash
  sudo /opt/agentic/app/scripts/ops/maintenance.sh on
  ```
- **GitHub write kill switch:** Set `GITHUB_WRITE_ENABLED=false` in `/opt/agentic/env/staging.env` and restart `api`, `agent-worker`, and `sandbox-manager`. `packages/github-client` refuses all branch/PR write calls while `false`.

---

## 10. Production Differences

Before opening production beyond staging testers:
1. **Separate GitHub App & VM:** Use a separate production GitHub App (distinct App ID, client secret, private key, webhook secret) on a dedicated production VM and database.
2. **No eval token & strict auth:** `EVAL_SERVICE_TOKEN` is **refused at startup** when `ENVIRONMENT=production`; `AUTH_MODE=dev` is **refused at startup**; `/docs`, `/redoc`, `/openapi.json` are disabled.
3. **Stronger sandbox isolation:** Move `sandbox-manager` and coding sandboxes onto a dedicated sandbox host or microVM runtime (e.g., Firecracker/gVisor) if expanding beyond trusted repositories you control.
4. **Restricted access & budgets:** Keep `ALLOWED_GITHUB_LOGINS` tightly scoped, enforce `USER_DAILY_TOKEN_LIMIT`, `MAX_ACTIVE_TASKS_PER_USER`, `MAX_ACTIVE_TASKS_PER_REPOSITORY`, and monitor `DailyTokenUsageNearLimit` alerts.
