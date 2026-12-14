# `cache_cleanup` Role

Deploys a durable, observable `systemd` timer (`homelab-cache-cleanup.timer`) and stdlib-only Python utility (`/usr/local/sbin/homelab-cache-cleanup`) on `monolith` to reclaim ephemeral caches on the 2 TB NVMe SSD without touching persistent application data.

## What It Cleans (and What It Never Touches)

- **Jellyfin ephemeral cache (`/var/lib/docker/volumes/jellyfin-stack_jellyfin_cache/_data`):**
  - `transcodes/` files older than `cache_cleanup_jellyfin_transcodes_max_age_hours` (default `24h`).
  - `temp/` files older than `cache_cleanup_jellyfin_temp_max_age_hours` (default `72h`), if present.
  - **Never touches** `/var/lib/docker/volumes/jellyfin-stack_jellyfin_config/_data`, SQLite databases (`.db`, `.sqlite*`), metadata, subtitles, backups, or `CACHEDIR.TAG`.
- **Ollama incomplete downloads (`/mnt/ollama_storage/ollama/data/models/blobs`):**
  - Strictly removes orphaned `*-partial` / `*-partial-*` files older than `cache_cleanup_ollama_partial_max_age_hours` (default `48h`).
  - **Never touches** active `sha256-*` blobs or `manifests/` / `manifests-v2/`.
- **Optional scoped Docker prune (`cache_cleanup_docker_prune_enabled: false` by default):**
  - Disabled by default because `tasks/disk_hygiene.yml` already runs weekly `homelab-docker-prune.timer`.
  - When enabled, runs only age-filtered `docker image prune -af --filter until=<hours>h` and `docker builder prune -af --filter until=<hours>h` (never `docker volume prune`).

## Usage

```bash
# Dry-run Ansible changes
ansible-playbook main.yml --tags cache_cleanup --check --diff

# Deploy role (scoped tag only)
ansible-playbook main.yml --tags cache_cleanup

# Safe dry-run on monolith (zero deletions)
ssh monolith "sudo /usr/local/sbin/homelab-cache-cleanup --dry-run --json"

# Run live via systemd and inspect journal output
ssh monolith "sudo systemctl start homelab-cache-cleanup.service && sudo journalctl -u homelab-cache-cleanup.service -n 50 --no-pager"
```
