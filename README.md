# porciya-bot 🍽

A Telegram bot for a group of friends who track what they eat. People post a photo of a meal
(plus, optionally, a screenshot of the macros from their calorie app). The bot sends the
images to Claude, saves the numbers in SQLite and replies with a short, funny review in
Ukrainian. In the evening it nudges everyone to post their daily summary. It also keeps
per-user stats and group leaderboards.

- Python 3.12, aiogram 3, the official `anthropic` SDK (vision + JSON-schema structured output)
- SQLite (WAL) via SQLAlchemy 2 async + Alembic, with migrations applied on startup
- APScheduler for the evening reminder and the weekly recap
- Docker image (amd64/arm64), docker-compose, Helm chart, GitHub Actions

## How it works

1. Someone posts 1–4 images: an album, or separate photos within `MEAL_WINDOW_SECONDS`
   (default 60 s). The bot waits `DEBOUNCE_SECONDS` (5 s) after the last photo and then
   treats them as one meal. The caption goes to the model as the user's notes.
2. One Claude call per meal. The model works out which image is the food and which is the
   screenshot, and returns structured JSON (`kind`, `dish`, `kcal`, macros, `macros_source`,
   `health_score`, `is_junk`, `portion_vs_logged`, `reply_text`, `joke`).
   - No screenshot: the model estimates the macros from the photo.
   - A screenshot of the whole day's totals: saved as that day's **daily summary**, which
     replaces the sum of meals in the stats. If it's posted before `SUMMARY_CUTOFF_HOUR`
     (04:00), it counts for the previous day.
   - A screenshot with no food photo: the bot asks for the photo and saves nothing.
3. The bot replies with the review plus a line of numbers it computes itself, and today's
   running total against your goal.
4. A photo sent after the review but still inside the window (for example, the screenshot 20 s
   after the food) re-analyses the meal with all its images. The stored meal is replaced and
   the review is edited in place.

The persona and its limits are in [`prompts/review.md`](prompts/review.md). It never jokes about
health conditions, never suggests extreme restriction, and turns kind when the caption says
the person feels bad. Users can set the roast level with `/roast`. The bot sends each user's
recent jokes to the model so it doesn't repeat itself.

## Telegram setup

1. In [@BotFather](https://t.me/BotFather): `/newbot` and copy the token.
2. **Turn off privacy mode** so the bot can see photos in groups: `/setprivacy` → pick the
   bot → **Disable**.
3. **Remove the bot from the group and add it again** (or make it an admin). Telegram only
   applies the privacy change after the bot rejoins.
4. Send `/chatid` in the group. This command works even in chats that aren't allowed yet. Put
   the ID (e.g. `-1001234567890`) into `ALLOWED_CHAT_IDS`. Separate several IDs with commas.
5. Optional: `ALLOW_PRIVATE=true` lets the bot work in direct messages too.

## Commands

| Command | What it does |
|---|---|
| `/goal 2000` | Set your daily kcal goal (`/goal off` removes it) |
| `/today` | Today's totals compared with your goal |
| `/stats [week\|month]` | Daily averages, junk meals, average health score, streaks, days over goal |
| `/top [week\|month]` | Group leaderboards: most meals, healthiest, junk king, most days over goal |
| `/roast off\|soft\|spicy` | Your roast level (default from `ROAST_DEFAULT`) |
| `/review` | Reply to a photo with this to re-evaluate it; the stored meal is replaced |
| `/chatid` | Show the chat ID |
| `/forgetme` | Delete all your data (confirm with `/forgetme yes`) |
| `/help` | Help |

## Configuration

All settings are environment variables. [`.env.example`](.env.example) lists every one.

| Variable | Default | Notes |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | required |
| `ANTHROPIC_API_KEY` | — | required |
| `ANTHROPIC_MODEL` | `claude-sonnet-5-5` | |
| `MAX_TOKENS` | `800` | Output cap per review. Raise it if you see `stop_reason=max_tokens` in logs |
| `ANTHROPIC_EFFORT` | `low` | `low`…`max`; low keeps reviews fast and inside `MAX_TOKENS` |
| `ANTHROPIC_FALLBACKS` | `true` | Server-side refusal fallback (`fallbacks: "default"`) |
| `ANTHROPIC_MAX_RETRIES` | `4` | SDK retries with exponential backoff on 429/5xx/network errors |
| `ALLOWED_CHAT_IDS` | empty | comma-separated group IDs |
| `ALLOW_PRIVATE` | `false` | |
| `DB_PATH` | `/data/porciya.db` | |
| `TIMEZONE` | `Europe/Warsaw` | sets day boundaries and job times |
| `DEFAULT_LANGUAGE` | `uk` | loads `locales/<lang>.yaml` |
| `REMINDER_TIME` | `21:00` | |
| `RECAP_DAY` / `RECAP_TIME` | `sun` / `20:00` | |
| `ROAST_DEFAULT` | `spicy` | `off`, `soft` or `spicy` |
| `MEAL_WINDOW_SECONDS` / `DEBOUNCE_SECONDS` | `60` / `5` | |
| `RATE_LIMIT_PER_HOUR` | `20` | meal analyses per user per hour |
| `SUMMARY_CUTOFF_HOUR` | `4` | |
| `LOG_LEVEL` | `INFO` | JSON logs to stdout |
| `HEALTH_PORT` | `8080` | `/healthz` (process alive), `/readyz` (DB reachable, polling started, `getMe` ok) |

The logs never include image data, secrets or full model output. Images are never saved.

## Run locally

```bash
uv sync
cp .env.example .env   # fill in tokens and ALLOWED_CHAT_IDS; set DB_PATH=./data/porciya.db
uv run porciya-bot
```

Tests and lint:

```bash
uv run ruff check . && uv run ruff format --check .
uv run pytest
```

## Docker

```bash
cp .env.example .env   # fill it in
docker compose up -d --build
docker compose logs -f
```

The SQLite database lives in the named volume `porciya-data`, mounted at `/data`, so it
survives `docker compose down` and `up` and container rebuilds. The container runs as UID
10001 with a read-only root filesystem.

## Kubernetes (Helm)

The chart is in [`charts/porciya-bot`](charts/porciya-bot). Releases publish it to
`oci://ghcr.io/<owner>/charts/porciya-bot`.

```bash
kubectl create namespace porciya
kubectl -n porciya create secret generic porciya-secrets \
  --from-literal=TELEGRAM_BOT_TOKEN=... --from-literal=ANTHROPIC_API_KEY=...

helm install porciya oci://ghcr.io/<owner>/charts/porciya-bot -n porciya \
  --set existingSecret=porciya-secrets \
  --set 'config.allowedChatIds={-1001234567890}'
```

- The bot always runs as **one replica with the `Recreate` strategy**, because long polling
  and SQLite don't support two instances at once.
- A PVC is mounted at `/data` (default 1Gi). Set `persistence.storageClass` and
  `persistence.size`, or pass `persistence.existingClaim`. The chart-created PVC carries
  `helm.sh/resource-policy: keep`, so `helm uninstall` won't delete your data.
- Secrets come either from `secrets.*` (the chart renders a Secret) or from `existingSecret`
  (works with External Secrets or Vault). Key names can be changed in `existingSecretKeys`.
- Non-secret settings go in a ConfigMap. A checksum annotation restarts the pod whenever the
  config changes.
- The pod runs as non-root with a read-only root filesystem (only `/data` and `/tmp` are
  writable), all capabilities dropped, seccomp `RuntimeDefault` and no privilege escalation.
  `fsGroup: 10001` makes the PVC writable.
- Optional settings: `serviceAccount`, `podAnnotations`, `nodeSelector`, `tolerations`,
  `affinity`, and `networkPolicy.enabled=true` (egress limited to DNS and TCP 443).

### Backups

Backups are off by default. Enable them with `backup.enabled=true`. A CronJob runs
`python -m porciya_bot.backup`, which uses SQLite's online backup API (the same one
`sqlite3 .backup` uses) followed by `PRAGMA integrity_check`.

- `backup.target=pvc` (default) writes timestamped copies to a second PVC and keeps
  `backup.keep` of them.
- `backup.target=s3` uploads with `aws s3 cp` to `backup.s3.bucket`/`prefix`. Set
  `backup.s3.endpoint` for MinIO, R2 or B2. `backup.s3.existingSecret` must contain
  `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`.
- With a ReadWriteOnce data PVC, the backup pod is pinned to the bot's node through
  `podAffinity` (`backup.colocateWithBot`).

Manual backup with Docker:

```bash
docker compose exec porciya-bot python -m porciya_bot.backup --dest-dir /data/backups --keep 7
```

To restore: stop the bot and copy a backup file over `/data/porciya.db`. Delete any
`porciya.db-wal` and `porciya.db-shm` files, then start the bot.

## Project layout

```
src/porciya_bot/
  main.py          wiring: settings, migrations, Claude, aiogram, scheduler, health
  config.py        pydantic-settings
  i18n.py          t("key", **kwargs) over locales/*.yaml
  meal_buffer.py   groups photos into meals (albums, window, debounce, revisions)
  analyzer.py      Claude call, JSON schema, validation, retry/fallback
  pipeline.py      download → analyze → store → reply
  scheduler.py     evening reminder + weekly recap (idempotent)
  handlers/        photos.py, commands.py
  db/              models.py, repo.py, stats.py
  health.py, access.py, ratelimit.py, formatting.py, backup.py, migrate.py
migrations/        Alembic
locales/uk.yaml    all user-facing strings
prompts/           review.md (persona), recap.md
charts/porciya-bot Helm chart
```

### Adding a language

Add `locales/en.yaml` with the same keys as `uk.yaml`. Handlers only call `t(key, lang)`, and
`users.language` already exists, so per-user or per-chat language switching only needs a
command that sets it. The language name is also passed to the model prompt.

## License

MIT
