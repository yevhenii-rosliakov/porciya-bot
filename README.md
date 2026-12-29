# porciya-bot 🍽

A Telegram bot for a group of friends who track what they eat. People post a photo of a meal
and/or a screenshot of the macros from their calorie app (FatSecret, D4F and similar; the
screenshot's numbers win over the photo), and screenshots of their workouts. The bot sends the
images to Claude, which rates the plate like a nutritionist (protein/fat/carbs balance,
what's on it, portion size) and delivers the verdict as a harsh, funny roast in Ukrainian.
The bot also counts calories: each dish's kcal and macros, calories burned in workouts,
and today's running total (`/today`).

- Python 3.15, aiogram 3, the official `anthropic` SDK (vision + JSON-schema structured output)
- SQLite (WAL) via SQLAlchemy 2 async + Alembic, with migrations applied on startup
- Docker image (amd64/arm64), docker-compose, Helm chart, GitHub Actions

## How it works

1. Someone posts 1–4 images: an album, or separate photos within `MEAL_WINDOW_SECONDS`
   (default 60 s). The bot waits `DEBOUNCE_SECONDS` (5 s) after the last photo and then
   treats them as one meal. The caption goes to the model as the user's notes. An entry
   copied from the calorie app as text (items with kcal) is trusted like a screenshot: its
   numbers are stored (`macros_source = text_log`) and aren't second-guessed from the photo.
2. Each meal goes through a few small Claude calls, each on the model configured for its task
   (see [Models per task](#models-per-task)):
   1. **classify** labels every image: food photo, macro screenshot of one meal, screenshot of
      the whole day's totals, workout screenshot, restaurant menu, or other.
   2. **extract** reads the numbers off any screenshot into strict JSON (kcal, protein, fat,
      carbs, alcohol and fibre when shown, burned exercise kcal for a day; or a workout's
      duration and burned kcal, confidence). If
      the answer is invalid or below `EXTRACT_MIN_CONFIDENCE`, it is retried once on
      `MODEL_EXTRACT_FALLBACK`.
   3. Then one of:
      - **review** — a food photo and/or a meal screenshot (plus, optionally, a restaurant
        menu or delivery-app dish card: its ingredients and weight feed the photo estimate,
        and its kcal, if listed, are used when there's no app screenshot). The screenshot
        is the source of truth: its numbers are stored. The photo is a second, independent per-component
        estimate (stored as `estimated_kcal`) used to check the logged numbers; it is stored
        instead only when there's no screenshot, or the screenshot clearly shows different
        food. If extraction gave up, the reviewer reads the screenshot itself. A screenshot
        alone is reviewed and stored too (if its numbers can't be read, nothing is stored).
      - **summary** — only a whole-day screenshot. Saved as that day's **daily summary**,
        which replaces the sum of the meals logged before it (and, if it shows them, the
        burned kcal and fibre), and the day gets roasted. Meals and workouts logged after it
        on the same day are added on top.
      - **activity** — a workout screenshot (gym, cardio…). Saved as a workout; a share
        of the burned kcal (`WORKOUT_EATBACK`, half by default) goes into the day's budget,
        and both numbers are shown to later reviews and in `/today`.
      - **reply** — not food, or a menu alone (the reply suggests the best pick): a short
        reply. Nothing is saved.
   A meal can also be described in words with `/eat two eggs, buttered toast`: it goes
   straight to **review** with no images, and the description is the only input
   (stored with `macros_source = text`, or `text_log` if it lists the kcal).
   **Yesterday.** If the `/eat` text or a caption starts with `вчора` or `yesterday`, with an
   optional time (`/eat вчора 19:30 борщ`), it is logged for yesterday at that time, or at
   noon. The reviewer then sees yesterday's totals, and the reply says which day it was logged
   for. It works for a workout or a day-summary screenshot too. No other dates.
3. The bot replies with the review (a score out of 10, what's wrong with the plate, what to
   swap, the kcal), written by the model; the bot appends the protein/fat/carbs lines, plus
   alcohol when there is any (or, for a workout, the burned kcal). The reviewer also labels
   the meal type (main meal, snack, drink, dessert): each is scored on its own scale, so
   an apple isn't marked down for having no protein. Alcohol (7 kcal/g) and fibre are
   stored per meal.
4. A photo sent after the review but still inside the window (for example, the screenshot 20 s
   after the food) re-analyses the meal with all its images. The stored meal is replaced and
   the review is edited in place.
5. A meal posted later (within `RESEND_WINDOW_MINUTES` of the previous one) is shown to the
   reviewer together with the previous meal. If it is the same food resent with corrections
   (a fixed screenshot, an adjusted portion), the earlier meal is replaced instead of being
   counted twice, and the reply speaks to what changed.

A day starts at 04:00 local time (`SUMMARY_CUTOFF_HOUR`), not at midnight: a snack at 00:30,
or a day summary posted then, belongs to the evening before, and `/today` still shows that day.

## Talking to the bot

- **Targets.** With age (18+), sex, height and weight the bot computes today's targets
  itself, in `profile.py`, and sends the numbers to Claude with every review, so the
  model never runs a formula of its own:
  - **Maintenance** is Mifflin-St Jeor BMR × an activity factor. After four weeks of
    logging it is learned from the data instead (`maintenance.py`): the average intake on
    complete days minus the weight trend × 7700 kcal/kg, once there are at least 14
    complete days and 4 weigh-ins spread over 14 days. `/today` and `/profile` say which
    one is used.
  - **Goal:** −20% of maintenance to lose (at most ~1% of body weight a week and
    1000 kcal a day), +10% to gain (150–500 kcal), never below 1200 kcal for women and
    1500 for men.
  - **Workouts:** `WORKOUT_EATBACK` (default half) of the kcal burned in workouts logged
    today, since trackers overstate them. On such a day the factor that leaves training
    out is used, so training isn't counted twice; the same for a day-summary screenshot
    with its own burned total.
  - **Protein:** a range by goal (1.2–1.6 g/kg to maintain, 1.6 with regular training;
    1.6–2.2 to lose or gain) and at least 1.2 g/kg from 65, counted on the weight at BMI
    27 for heavier people. **Fibre:** 14 g per 1000 kcal, at least 25 g.
  - **Special conditions:** pregnancy, breastfeeding, or a medical condition where a
    doctor should set the diet. With one, the goal is always maintenance, there's no
    protein upsell (no protein target at all for a medical condition) and `/today` asks
    them to follow their doctor's targets.

  The activity factors, goal and special condition are read by Claude (task `profile`)
  off `/activity` and `/about` whenever they change, and for existing users once at
  startup.
- **Corrections.** A reply under the bot's review of *your own* meal goes to the `correct`
  task. If it gives facts ("it was half", "no oil", "it's 450 kcal"), the stored meal is
  recomputed (`macros_source = corrected`) and the reply shows the old and new kcal.
  Anything else gets a normal chat answer. A reply under your own workout works the same way
  ("it was 40 minutes", "burned 300"). Replies under someone else's meal or workout never
  change it.
- **Undo.** `/undo` as a reply to the bot's review (or to your own photo) deletes that meal,
  workout or day summary (the day is then counted from its meals again). Plain `/undo` deletes your latest entry in this chat from the last
  `UNDO_WINDOW_HOURS`.
- **Profile.** Everyone can tell the bot their age (`/age`, adults only: under 18 is
  refused), sex (`/sex`), height
  (`/height`), daily activity (`/activity`), anything else about themselves (`/about`:
  goals, restrictions…) and weight (`/weight`). All of it goes to Claude with every review
  and chat reply, so the daily need and the roast fit the person. With age, sex, height and
  weight the bot computes the BMR and the targets itself (see Targets). `/profile` shows
  what the bot knows.
- **Weight.** `/weight 102` saves a weigh-in and prints the change in kg and % since the
  previous one, and since the first one. There is one weigh-in a day: a second `/weight` on
  the same day replaces the first. `/weight -` deletes the latest weigh-in.
- **Replies and mentions.** Reply to one of the bot's messages, or mention `@yourbot` in a
  message, and Claude answers it (prompt: [`prompts/chat.md`](prompts/chat.md)). If the
  mention is itself a reply to a friend's message, that message is passed along too. Replies
  between people are ignored. In a private chat every text message gets an answer. Claude
  sees the person's meals and workouts logged today, so "what did I eat today?" works.
  Chat replies have their own `RATE_LIMIT_PER_HOUR` budget.
- **Scheduled posts** (`scheduler.py`), in every group in `ALLOWED_CHAT_IDS`, on the bot's
  `TIMEZONE`:
  - **Evening digest** at `EVENING_DIGEST_HOUR`: a line per person who logged something in
    the group today, kcal and protein against their targets, the same numbers as `/today`.
    Nobody logged, no post.
  - **Weekly recap** on `WEEKLY_RECAP_WEEKDAY` at the same hour, instead of that day's
    digest: the `/top` table, the names of people whose last weigh-in is over 7 days old,
    and a short comment by Claude ([`prompts/recap.md`](prompts/recap.md); one paid call per
    group, counted toward `DAILY_ANALYSIS_CAP`). If the call fails, the table goes out alone.
  - `/remind off` leaves a person out of both. `EVENING_DIGEST_ENABLED=false` and
    `WEEKLY_RECAP_ENABLED=false` turn them off for the whole bot.
  - What was handled last is stored per group, so a restart doesn't repeat a post. If the bot
    was down at the hour, it posts once it's back, until the day ends
    (`SUMMARY_CUTOFF_HOUR`).
- **What's new.** On startup the bot posts the notes from [`changelog.yaml`](changelog.yaml)
  to each group in `ALLOWED_CHAT_IDS` that hasn't seen the newest release yet. The last
  announced version is stored per chat, so a plain restart posts nothing. **Add an entry at
  the top of `changelog.yaml` with every release** that users should hear about.

The persona and its limits are in [`prompts/persona.md`](prompts/persona.md), shared by
every task that writes to the chat; each task has its own prompt next to it. It never jokes about
health conditions, never suggests extreme restriction, and turns kind when the caption says
the person feels bad. The roast is always at full strength. The bot sends each user's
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
| `/today` | Today's kcal and macros, kcal burned in workouts and how much of it went into the budget, the calorie target and what's left, protein and fibre vs their targets |
| `/week` | The last 7 days: kcal per day (partly logged days marked), averages over complete days vs the target, fibre, the average meal score and junk-meal count, workouts, the monthly weight average, and how app screenshots compare with the photo estimates |
| `/top` | The last 7 days for everyone who logged in this chat: complete days, days with the protein target hit, average meal score, junk meals, workouts. The numbers are each person's own, as in their `/week`; nobody's weight is shown |
| `/eat …` | Log a meal described in words, no photo; `/eat вчора 19:30 …` logs it for yesterday |
| `/undo` | Delete a meal, workout or day summary (reply to its review), or your latest entry |
| `/remind off` | Leave yourself out of the evening digest and the weekly recap (`/remind on` to come back) |
| `/lang en` | Language for you (`uk`, `en`); the reviews follow it too |
| `/weight 102` | Save your weight; prints the change since last time and since the start, and the 30-day average vs the 30 days before. Again on the same day replaces it; `/weight -` deletes the latest |
| `/age 32` | Your age (18+; `/age -` clears it) |
| `/sex ч` / `/sex ж` | Your sex, for the BMR formula (`/sex -` clears it) |
| `/height 180` | Your height in cm (`/height -` clears it) |
| `/activity …` | Your daily activity, free text (`/activity -` clears it) |
| `/about …` | Anything about yourself: goals, restrictions (`/about -` clears it) |
| `/tz Europe/Kyiv` | Your timezone, for your day boundaries everywhere (`/tz -` goes back to `TIMEZONE`). Scheduled posts still go out on the bot's time |
| `/profile` | What the bot knows about you, your targets (calories, protein range, fibre) and weight trend |
| `/chatid` | Show the chat ID |
| `/forgetme` | Delete your data (confirm with `/forgetme yes`); the usage record for the admin reports stays |
| `/admin` | Usage and cost reports, for `ADMIN_USER_IDS` only, see [Admin reports](#admin-reports) |
| `/help` | Help |

## Configuration

All settings are environment variables. [`.env.example`](.env.example) lists every one.

| Variable | Default | Notes |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | required |
| `ANTHROPIC_API_KEY` | — | required |
| `MODEL_CLASSIFY` | `claude-haiku-5-5` | see [Models per task](#models-per-task) |
| `MODEL_EXTRACT` | `claude-haiku-5-5` | |
| `MODEL_EXTRACT_FALLBACK` | `claude-sonnet-5-6` | one retry when extraction fails |
| `EXTRACT_MIN_CONFIDENCE` | `0.7` | extraction below this is retried on the fallback model |
| `MODEL_REVIEW` | `claude-sonnet-5-6` | |
| `MODEL_SUMMARY` | `claude-sonnet-5-6` | |
| `MODEL_ACTIVITY` | `claude-sonnet-5-6` | |
| `MODEL_REPLY` | `claude-sonnet-5-6` | |
| `MODEL_CORRECT` | `claude-sonnet-5-6` | replies under a meal's review |
| `MODEL_PROFILE` | `claude-haiku-5-5` | activity factors and goal from `/activity`, `/about` |
| `MAX_TOKENS` | `4000` | Output cap for review/summary/reply, thinking included. Raise it if you see `stop_reason=max_tokens` in logs |
| `ANTHROPIC_EFFORT` | `medium` | Effort for review/summary/reply, `low`…`max`; medium gives the model room to come up with jokes that land. Classify/extract always run at `low` |
| `ANTHROPIC_FALLBACKS` | `true` | Server-side refusal fallback (`fallbacks: "default"`), sent only to models that support it (not Haiku) |
| `ANTHROPIC_MAX_RETRIES` | `4` | SDK retries with exponential backoff on 429/5xx/network errors |
| `ALLOWED_CHAT_IDS` | empty | comma-separated group IDs |
| `ALLOW_PRIVATE` | `false` | |
| `ADMIN_USER_IDS` | empty | comma-separated Telegram user IDs that may use `/admin` |
| `DB_PATH` | `/data/porciya.db` | |
| `TIMEZONE` | `Europe/Warsaw` | sets day boundaries, together with `SUMMARY_CUTOFF_HOUR`, for everyone without a `/tz` of their own, and the time of scheduled posts |
| `DEFAULT_LANGUAGE` | `uk` | loads `locales/<lang>.yaml` |
| `MEAL_WINDOW_SECONDS` / `DEBOUNCE_SECONDS` | `60` / `5` | |
| `RESEND_WINDOW_MINUTES` | `120` | a meal resent with corrections within this time replaces the earlier one instead of counting twice; `0` turns it off |
| `RATE_LIMIT_PER_HOUR` | `20` | meal analyses per user per hour (chat replies have their own budget of the same size). A failed analysis (download error, no usable image, Claude unavailable) and a follow-up photo to the same meal don't count. Kept in the DB, so a restart doesn't reset it |
| `DAILY_ANALYSIS_CAP` | `500` | paid analyses (meals, re-analyses after a follow-up photo, chat replies) for the whole bot per local calendar day, a guard against runaway spend; `0` turns it off |
| `UNDO_WINDOW_HOURS` | `24` | how far back plain `/undo` looks |
| `SUMMARY_CUTOFF_HOUR` | `4` | the local hour (0–12) a new day starts at, for everything: meals, workouts, day summaries, `/today`, `/week`, targets. At 00:30 it's still the evening before. (Only `DAILY_ANALYSIS_CAP` follows calendar days.) |
| `WORKOUT_EATBACK` | `0.5` | share (0–1) of workout kcal added to the day's calorie budget; trackers overstate burned calories |
| `EVENING_DIGEST_ENABLED` / `EVENING_DIGEST_HOUR` | `true` / `21` | the evening post in each allowed group, at this local hour |
| `WEEKLY_RECAP_ENABLED` / `WEEKLY_RECAP_WEEKDAY` | `true` / `sunday` | the weekly post, on this day (`monday`…`sunday`) at the same hour, instead of the digest |
| `LOG_LEVEL` | `INFO` | JSON logs to stdout |
| `HEALTH_PORT` | `8080` | `/healthz` (process alive), `/readyz` (DB reachable, polling started, `getMe` ok) |

The logs never include image data, secrets or full model output. Images are never saved.
Claude reads JPEG, PNG, GIF and WebP. An image in another format (HEIC sent "as a file" from
an iPhone, for example) is skipped. One over 5 MB is downscaled in memory, and skipped only if
that fails. If nothing usable is left the bot asks for it to be sent as a regular photo, which
Telegram converts to JPEG.

`ANTHROPIC_MODEL` is gone: set the `MODEL_*` variables instead (an old `ANTHROPIC_MODEL` is
ignored).

### Models per task

Every Claude call names a task, and `ModelRouter.get_model(task)` (in `llm.py`) maps it to the
model from config. No other code names a model.

| Task | Setting | Default | What it does |
|---|---|---|---|
| classify | `MODEL_CLASSIFY` | Haiku | label each image of a meal |
| extract | `MODEL_EXTRACT` → `MODEL_EXTRACT_FALLBACK` | Haiku → Sonnet | screenshot numbers to strict JSON |
| review | `MODEL_REVIEW` | Sonnet | rate the plate against the logged macros, roast |
| summary | `MODEL_SUMMARY` | Sonnet | roast a whole-day summary screenshot |
| activity | `MODEL_ACTIVITY` | Sonnet | comment on a workout screenshot |
| reply | `MODEL_REPLY` | Sonnet | not-food replies, replies to the bot, @mentions, the weekly recap's comment |
| correct | `MODEL_CORRECT` | Sonnet | a reply under your meal's or workout's review: correct it or just answer |
| profile | `MODEL_PROFILE` | Haiku | activity factors and weight goal from `/activity` and `/about` |

In Helm these are `config.models.*` and `config.extractMinConfidence`.

Each call is logged as `claude call` with `task`, `model`, `served_by` (differs after a refusal
fallback), `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`,
`latency_ms` and `stop_reason`, so you can sum tokens per model and price them, e.g.:

```bash
kubectl logs deploy/porciya-bot | jq -s 'map(select(.msg=="claude call"))
  | group_by(.model) | map({model: .[0].model, calls: length,
    input: (map(.input_tokens) | add), output: (map(.output_tokens) | add)})'
```

## Admin reports

Every Claude call is stored in the `llm_calls` table with the person it was made for, its
tokens and an estimated cost. The same reports come from the bot and from the container:

| In a private chat with the bot | In the container | Shows |
|---|---|---|
| `/admin` | `porciya-admin` | today, 7 and 30 days: people, calls, failures, cost; today's analyses against `DAILY_ANALYSIS_CAP` |
| `/admin users 30` | `porciya-admin users --days 30` | tokens and cost per person |
| `/admin tasks 30` | `porciya-admin tasks --days 30` | tokens and cost per model and task |
| `/admin days 30` | `porciya-admin days --days 30` | tokens and cost per day |
| `/admin errors 30` | `porciya-admin errors --days 30` | failed Claude calls |

```bash
docker compose exec porciya-bot porciya-admin users --days 30
kubectl -n porciya exec deploy/porciya-bot -- porciya-admin users --days 30
```

- **Access.** Put your Telegram user ID into `ADMIN_USER_IDS` (Helm: `config.adminUserIds`).
  To find it, send `/chatid` to the bot in a private chat: there the chat ID is your user ID.
  `/admin` works in a private chat even with `ALLOW_PRIVATE=false`; in a group the bot only
  asks to move there, and it doesn't answer other people at all.
- **Period.** Calendar days in `TIMEZONE`, today included; 7 without a number. `in` is all
  input tokens, cached ones included.
- **Cost** is an estimate at the list prices in `pricing.py`, fixed when the call is made. The
  bill is in the [Claude Console](https://platform.claude.com/). Calls to a model without a
  price there are listed under the report.
- **People** are listed under the `users` table with their Telegram ID, name and @username, as
  of their latest call. This record is kept after `/forgetme`, which tells the person so.
  `(no user)` is the weekly recap.
- Counting starts with the version that added this; earlier calls are only in the logs.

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
- On shutdown (a deploy, a node drain) the bot stops taking updates, analyses the photos it
  already has and only then exits, within `terminationGracePeriodSeconds` (120 by default).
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
`sqlite3 .backup` uses) followed by `PRAGMA integrity_check`. With
`backup.verifyRestore=true` (the default) it also restores each new backup into a scratch
copy and runs the migrations on it, so a backup that couldn't actually be restored fails the
job instead of being found out on the day you need it.

- `backup.target=pvc` (default) writes timestamped copies to a second PVC and keeps
  `backup.keep` of them.
- `backup.target=s3` uploads with `aws s3 cp` to `backup.s3.bucket`/`prefix`. Set
  `backup.s3.endpoint` for MinIO, R2 or B2. `backup.s3.existingSecret` must contain
  `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`.
- With a ReadWriteOnce data PVC, the backup pod is pinned to the bot's node through
  `podAffinity` (`backup.colocateWithBot`).

Manual backup with Docker:

```bash
docker compose exec porciya-bot python -m porciya_bot.backup --dest-dir /data/backups --keep 7 --verify-restore
```

To restore: stop the bot and copy a backup file over `/data/porciya.db`. Delete any
`porciya.db-wal` and `porciya.db-shm` files, then start the bot.

## Project layout

```
src/porciya_bot/
  main.py          wiring: settings, migrations, Claude, aiogram, health
  config.py        pydantic-settings
  clock.py         when a day starts and ends
  i18n.py          t("key", **kwargs) over locales/*.yaml
  meal_buffer.py   groups photos into meals (albums, window, debounce, revisions)
  llm.py           per-task model routing, the API call, usage/latency logging
  analyzer.py      the tasks: classify, extract, review, summary, activity, reply; schemas
  pipeline.py      download → analyze → store → reply
  usage.py         stores every call's tokens and cost, and who it was for
  pricing.py       Claude list prices
  admin.py         admin reports and the porciya-admin command
  backdate.py      "вчора 19:30 …": logging for yesterday
  chat.py          answers replies to the bot and @mentions
  profile.py       profile payload for Claude, BMR, daily targets, weight change and trend
  leaderboard.py   the group's last 7 days, for /top
  maintenance.py   maintenance learned from logged intake and the weight trend
  profile_factors.py  activity factors and goal read off /activity and /about
  changelog.py     posts "what's new" once per release
  scheduler.py     the evening digest and the weekly recap
  handlers/        photos.py, commands.py, chat.py, admin.py
  db/              models.py, repo.py, stats.py
  ratelimit.py     per-user hourly limits and the daily cap, kept in the DB
  images.py        downscales images over 5 MB
  split.py         splits messages over Telegram's length limit
  health.py, access.py, formatting.py, backup.py, migrate.py
migrations/        Alembic
locales/           all user-facing strings: uk.yaml (default), en.yaml
prompts/           persona.md (shared persona and limits) + one prompt per task
changelog.yaml     release notes posted to the groups
charts/porciya-bot Helm chart
```

### Adding a language

Add `locales/<lang>.yaml` with the same keys as `uk.yaml` (a test checks `en.yaml` has every
key). `/lang <lang>` then offers it, and the command menu is registered for Telegram
clients in that language. The language name is passed to the model, so reviews follow the
user's language; the prompts themselves stay in Ukrainian.

## License

MIT
