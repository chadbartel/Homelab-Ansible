# Sports Betting Lab (NBA 2026-27 Paper-Betting Lab)

Modular NBA paper-betting lab running as an isolated CPU-only Docker service on `monolith` (port `8086`), backed by single-table **Amazon DynamoDB** persistence, free-tier sports APIs (**API-Sports NBA v2** and **The Odds API v4**), NBA RSS news aggregation, and local Ollama (`huihui_ai/qwen3-abliterated:8b-v2`) injury/news sentiment analysis.

## Architecture Overview

- **Application (`apps/sports_betting_lab/app/`)** — Python 3.12+, Poetry, FastAPI read-only dashboard, `boto3` DynamoDB resource repository (zero `Scan` operations), `httpx` + `feedparser` adapters, deterministic Elo + Quarter-Kelly hybrid engine, and `America/New_York` APScheduler.
- **Infrastructure (`apps/sports_betting_lab/infra/`)** — Self-contained Python 3.14+ AWS CDK v2 stack using bootstrap qualifier `agy01`, permissions boundary `antigravity-cdk-boundary`, zero KMS CMKs, zero VPCs, and zero `AWS::IAM::AccessKey` resources.
- **Homelab Orchestration (`roles/sports_betting_lab/`)** — Isolated CPU-only Docker Compose V2 stack on `monolith` (`/opt/docker-stacks/sports-betting-lab-stack.yml`), reusing existing `http://ollama:11434` over `homelab-bridge` without touching Pi-hole, Unbound, Nginx Proxy Manager, or `trading_lab`.

## DynamoDB Single-Table Schema (`sports-betting-lab`)

- **Primary Key:** `pk` (String), `sk` (String)
- **Global Secondary Index (`gsi1`):** `gsi1pk` (String), `gsi1sk` (String), `ProjectionType: ALL`
- **Billing:** `PAY_PER_REQUEST` default (or Always Free `PROVISIONED` 5 RCU / 5 WCU via `-c billing_mode=PROVISIONED`), `RemovalPolicy.RETAIN`, `PointInTimeRecoveryEnabled: false`.

| Entity | `pk` | `sk` | `gsi1pk` | `gsi1sk` | Key Attributes |
| --- | --- | --- | --- | --- | --- |
| **Team Stats** | `LEAGUE#NBA` | `TEAM#<team_id>` | - | - | `name`, `abbreviation`, `conference`, `division`, `wins`, `losses`, `home_wins`, `home_losses`, `away_wins`, `away_losses`, `streak`, `ppg`, `oppg`, `point_diff`, `fg_pct`, `three_pt_pct`, `rebounds_pg`, `turnovers_pg`, `elo_rating`, `games_played`, `last_game_date`, `updated_at` |
| **Paper Bet** | `BET#<bet_id>` | `META` | `BET_STATUS#<PENDING\|WON\|LOST\|PUSH>` | `<commence_time_iso>#<bet_id>` | `game_id`, `league`, `home_team`, `away_team`, `market` (`h2h`/`spreads`), `selection`, `line`, `bookmaker`, `american_odds`, `decimal_odds`, `implied_probability`, `devigged_probability`, `model_probability`, `ev`, `kelly_fraction`, `stake`, `sentiment_score`, `sentiment_rationale`, `key_injuries`, `closing_decimal_odds`, `clv`, `final_home_score`, `final_away_score`, `status`, `realized_pnl`, `placed_at`, `settled_at` |
| **Game Evaluation** | `EVAL#NBA#<YYYY-MM-DD>` | `GAME#<game_id>` | `EVAL_LEAGUE#NBA` | `<evaluated_at_iso>#<game_id>` | `baseline_home_prob`, `sentiment_adjustment`, `adjusted_home_prob`, `best_market`, `best_selection`, `best_bookmaker`, `best_decimal_odds`, `best_implied_prob`, `best_devigged_prob`, `computed_edge`, `confidence`, `decision` (`BET`/`PASS`), `pass_reason`, `bet_id`, `sentiment_rationale` |
| **Bankroll Ledger** | `LEDGER#NBA` | `STATE` | - | - | `starting_bankroll` (`1000.0`), `current_bankroll`, `open_exposure`, `realized_pnl`, `wins`, `losses`, `pushes`, `peak_bankroll`, `max_drawdown`, `updated_at` |
| **API Quota Snapshot** | `QUOTA#NBA` | `PROVIDER#<API_SPORTS\|THE_ODDS_API>` | - | - | `remaining`, `used`, `limit`, `updated_at` |

## Least-Privilege IAM Access Policy

`SportsBettingAccessConstruct` creates `AWS::IAM::ManagedPolicy` (`sports-betting-lab-dynamodb-rw`) permitting **only**:
- `dynamodb:GetItem`
- `dynamodb:BatchGetItem`
- `dynamodb:PutItem`
- `dynamodb:UpdateItem`
- `dynamodb:BatchWriteItem`
- `dynamodb:Query`
- `dynamodb:DescribeTable`

Scoped strictly to `table.table_arn` and `<table-arn>/index/*`. Explicitly excludes `dynamodb:DeleteTable`, `dynamodb:DeleteItem`, `dynamodb:Scan`, `dynamodb:UpdateTable`, `dynamodb:*`, and wildcard `Resource: "*"`.

Because `antigravity-cdk-boundary` permits `iam:CreateUser` with `PermissionsBoundary` attached (verified against `aws-shared-infra`'s live `homelab-sns-publisher`), the stack creates bounded user `homelab-sports-betting` with no console login profile and no CloudFormation `AWS::IAM::AccessKey`.

## Free-Tier API Quota Budgets & Guardrails

| Provider | Free Tier Limit | App Usage Pattern | Built-In Guardrail |
| --- | --- | --- | --- |
| **API-Sports NBA v2** | 10 req/min, 100 req/day | `seed-teams` (~32 calls one-time); daily `settle-games` (2-3 calls/day for `/games` + `/standings`) | Enforces `<= 8 req/min` (`API_SPORTS_MAX_RPM=8`), parses `x-ratelimit-requests-remaining` / `X-RateLimit-Remaining`, and halts cleanly if remaining `< 10` (`API_SPORTS_MIN_DAILY_REMAINING=10`). |
| **The Odds API v4** | 500 credits/month | `evaluate-slate` calls `/sports/basketball_nba/odds` (`regions=us`, `markets=h2h,spreads`, 2 credits/call; 3 calls/day = ~180 credits/month) | Never calls `/historical` (10x cost) or `/scores`. Parses `x-requests-remaining` / `x-requests-used` and halts cleanly if remaining `< 25` (`ODDS_API_MIN_CREDITS_REMAINING=25`). |
| **NBA RSS Feeds** | Free / Unmetered | ESPN, RealGM, Yahoo, CBS Sports (configurable via `RSS_FEEDS`) | Deduplicates by normalized title/link, tolerates undated CBS items, strips pundit picks/power-rankings noise, matches 48h articles via canonical NBA team aliases. |

## Post-Deploy CDK & IAM Credential Activation Steps

1. **Synthesize and deploy the CDK stack (`us-west-2`, `agy01`):**
   ```bash
   cd apps/sports_betting_lab/infra
   poetry install
   poetry run cdk diff
   poetry run cdk deploy
   ```
2. **Mint scoped IAM credentials out-of-band (never in CDK/Git):**
   - Default mode (dedicated bounded user `homelab-sports-betting`):
     ```bash
     aws iam create-access-key --user-name homelab-sports-betting --region us-west-2
     ```
   - Alternative (if attaching the policy to an existing homelab IAM user via `-c create_iam_user=false`):
     ```bash
     POLICY_ARN=$(aws cloudformation describe-stacks \
       --stack-name sports-betting-lab-stack \
       --region us-west-2 \
       --query "Stacks[0].Outputs[?OutputKey=='SportsBettingDynamoDbPolicyArn'].OutputValue" \
       --output text)
     aws iam attach-user-policy --user-name <existing-homelab-user> --policy-arn "$POLICY_ARN"
     ```
3. **Store secrets in Ansible Vault (`ansible-vault edit vault.yml`) or local `.env`:**
   - `vault_sports_betting_api_sports_key` (`API_SPORTS_KEY`)
   - `vault_sports_betting_the_odds_api_key` (`THE_ODDS_API_KEY`)
   - `vault_sports_betting_aws_access_key_id` (`AWS_ACCESS_KEY_ID`)
   - `vault_sports_betting_aws_secret_access_key` (`AWS_SECRET_ACCESS_KEY`)
4. **Verify table, seed 30 NBA teams, and dry-run slate evaluation:**
   ```bash
   cd apps/sports_betting_lab
   poetry run python -m app.cli verify-table
   poetry run python -m app.cli seed-teams
   poetry run python -m app.cli evaluate-slate --dry-run
   ```
5. **Deploy isolated container on `monolith` (read-only dashboard on port `8086`):**
   ```bash
   .venv/bin/ansible-playbook main.yml --tags sports_betting_lab
   ```

## CLI & Dashboard Endpoints

- **CLI Commands:**
  - `python -m app.cli verify-table`
  - `python -m app.cli seed-teams`
  - `python -m app.cli evaluate-slate [--dry-run]`
  - `python -m app.cli settle-games [--date YYYY-MM-DD]`
- **Read-Only FastAPI Endpoints (`:8086`):**
  - `GET /` — Dark-mode HTML dashboard (bankroll, ROI, record, drawdown, paper bets + `qwen3` rationales, evaluations, Elo leaderboard, API quota counters)
  - `GET /health` — DynamoDB + Ollama + scheduler health check
  - `GET /api/summary` — Bankroll ledger, open bets count, team count, quota counters, Ollama/scheduler status
  - `GET /api/teams` — NBA team Elo & stats leaderboard
  - `GET /api/bets` — Open & settled paper bets (optional `?status=PENDING|WON|LOST|PUSH`)
  - `GET /api/evaluations` — Bet & pass game evaluations (optional `?date=YYYY-MM-DD`)
