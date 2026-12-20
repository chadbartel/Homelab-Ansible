# Pending Vault Secrets (`SECRETS_TODO.md`)

Add the following optional/recommended keys to `vault.yml` using `ansible-vault edit vault.yml` when ready. All keys below have safe fallbacks so `ansible-playbook main.yml --tags trading_lab` remains deployable and idempotent immediately.

## Trading Lab (`roles/trading_lab`)

| Vault Variable | Required? | Purpose | Fallback Behavior When Unset |
| --- | --- | --- | --- |
| `vault_alpaca_api_key` | Optional (Paper Trading API) | Alpaca Paper Trading API Key ID (`paper-api.alpaca.markets`) | App automatically runs in **Internal Virtual Ledger Mode** backed by TimescaleDB (`trading-lab-db`) |
| `vault_alpaca_secret_key` | Optional (Paper Trading API) | Alpaca Paper Trading API Secret Key (`paper-api.alpaca.markets`) | App automatically runs in **Internal Virtual Ledger Mode** backed by TimescaleDB (`trading-lab-db`) |
| `vault_trading_lab_db_password` | Recommended | PostgreSQL/TimescaleDB password for `trading_lab` database user | Uses deterministic internal default (`trading_lab_timescale_2026`) so repeated runs do not cause DB auth drift |
| `vault_trading_lab_auth_username` | Required (`trading_lab_auth_enabled: "true"`) | HTTP Basic Auth username locking `https://trading.chadbartel.duckdns.org` and all `/api/*` endpoints (including cycle/reflection triggers) | App **fails closed** (`HTTP 503`) until both `vault_trading_lab_auth_username` and `vault_trading_lab_auth_password` are added via `ansible-vault edit vault.yml` |
| `vault_trading_lab_auth_password` | Required (`trading_lab_auth_enabled: "true"`) | HTTP Basic Auth password locking `https://trading.chadbartel.duckdns.org` and all `/api/*` endpoints | App **fails closed** (`HTTP 503`) until both `vault_trading_lab_auth_username` and `vault_trading_lab_auth_password` are added via `ansible-vault edit vault.yml` |

## Existing Vault Keys Reused (Already Present in `vault.yml` / `vars.yml`)

- `vault_pihole_admin_password` (via `pihole_web_password`) — Used by `roles/trading_lab` to idempotently register the local DNS A record via Pi-hole v6 REST API (`/api/config/dns/hosts`).
- `vault_npm_admin_password` (via `npm_admin_password`) — Used by `roles/trading_lab` to idempotently resolve the existing Let's Encrypt wildcard certificate (`*.chadbartel.duckdns.org`) and register the HTTPS proxy host via Nginx Proxy Manager REST API.

## Jellyfin Favorites SNS Publisher (`roles/jellyfin_favorites_publisher`)

| Vault Variable | Required? | Purpose |
| --- | --- | --- |
| `vault_jellyfin_api_key` | Required | Local Jellyfin API key (`X-Emby-Token`) used to read favorite audio tracks |
| `vault_jellyfin_user_id` | Required | Target Jellyfin User ID whose favorite audio tracks are exported |
| `vault_homelab_sns_topic_arn` | Required | Target AWS SNS topic ARN (`shared-event-bus` from `aws-shared-infra`) |
| `vault_homelab_sns_aws_access_key_id` | Required | Out-of-band IAM access key ID for least-privilege `homelab-sns-publisher` user |
| `vault_homelab_sns_aws_secret_access_key` | Required | Out-of-band IAM secret access key for least-privilege `homelab-sns-publisher` user |

## Sports Betting Lab (`roles/sports_betting_lab`)

| Vault Variable | Required? | Purpose | Fallback Behavior When Unset |
| --- | --- | --- | --- |
| `vault_sports_betting_github_deploy_key` | Required | Private OpenSSH key (YAML `\|` block) for a read-only GitHub Deploy Key registered on private repo `chadbartel/sports-betting-lab` (installed at `/root/.ssh/sports_betting_lab_deploy_key`, `0600`) | Pre-flight `assert` fails fast before `git` clone with setup instructions |
| `vault_sports_betting_aws_access_key_id` | Required | Out-of-band IAM access key ID for bounded `homelab-sports-betting` user (`sports-betting-lab-dynamodb-rw`) | Container starts but `/health` reports `db_ok: false` until key is added |
| `vault_sports_betting_aws_secret_access_key` | Required | Out-of-band IAM secret access key for bounded `homelab-sports-betting` user | Container starts but `/health` reports `db_ok: false` until key is added |
| `vault_the_odds_api_key` | Required for live slate eval | The Odds API free-tier key (`500 credits/month`) | Scheduled `evaluate_slate` raises `ConfigurationError`; AWS Lambda failover still runs |
| `vault_api_sports_key` | Required for seeding/settlement | API-Sports NBA free-tier key (`100 req/day`) | Scheduled `settle_games` raises `ConfigurationError`; AWS Lambda failover still runs |
| `vault_sports_betting_auth_username` | Required (`sports_betting_lab_auth_enabled: "true"`) | HTTP Basic Auth username locking `https://betting.chadbartel.duckdns.org` and `/api/*` | App **fails closed** (`HTTP 503`) until configured |
| `vault_sports_betting_auth_password` | Required (`sports_betting_lab_auth_enabled: "true"`) | HTTP Basic Auth password locking `https://betting.chadbartel.duckdns.org` and `/api/*` | App **fails closed** (`HTTP 503`) until configured |
