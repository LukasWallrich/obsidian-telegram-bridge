# Obsidian Telegram Resource Bridge

> **Warning:** This project is vibe-coded with [Claude Code](https://claude.ai/claude-code) and has only a few tests. It works well for my personal workflow, but use it with care — review the code before trusting it with your vault.

## Why?

I save articles, papers, and ideas throughout the day but rarely revisit them. This bridge closes the loop: send a link or voice note to Telegram, and a structured Obsidian note appears — summarised, tagged, and linked to related notes already in the vault. Scheduled reflection prompts and spaced-repetition revisits turn passive capture into active knowledge building.

## What It Does

```
You (Telegram)
     ↓
Telegram Bot API  ← stores updates for up to 24h while Mac is offline
     ↓ (polls every 2 min via launchd)
local/poller.py
  1. Fetches updates, groups messages into sessions (>5 min gap = new session)
  2. Waits 90s for composing, or /save to process immediately
  3. Downloads media (voice→text via OpenRouter, PDF→text, image→/tmp)
  4. Fetches URLs via Jina Reader (YouTube transcripts when available)
  5. Finds semantically related notes via the headless vault index (bge-micro-v2)
  6. Pipes prompt to Claude CLI → structured Markdown note
  7. Saves to Obsidian vault with frontmatter, tags, and [[wikilinks]]
  8. Reads the note aloud and embeds the audio under its title
  9. Optionally renders to GitHub Pages for mobile reading
 10. Replies on Telegram with confirmation, related note count, and the audio
```

---

## Features

### Save Resources

Send content to Telegram and get a structured Obsidian note:

| Input | What happens |
|-------|-------------|
| **URL** | Fetched via Jina Reader, summarised by Claude |
| **PDF** | Text extracted, original saved to `Attachments/`, embedded in note |
| **Image** | Saved to `Attachments/`, described by Claude vision (add "transcribe" to caption for full text extraction) |
| **Voice note** | Transcribed by Cohere Transcribe 2 via OpenRouter, used as context for summarisation |
| **Text document** (.md, .txt) | Content extracted, saved to `Attachments/` |
| **Plain text** | Used as context alongside other messages |
| **Combinations** | URL + voice note = summary + personal context |

Every note automatically includes semantically related notes from the vault as [[wikilinks]].

The writing rules are in `prompts/note_prompt.md`, which is read afresh for every
note. Notes, spoken scripts, `/ask` answers and photo to-dos use the newest Claude
Sonnet through the CLI's `sonnet` alias. To stay on one version, set `CLAUDE_MODEL`
in `.env` to a full model ID. Reflections and revisit questions follow the newest
Haiku and Opus in the same way. The wiki is written by the newest Opus and checked
by the newest GPT Sol in Codex, and each page records both versions.

### Spoken Notes

Every saved note is read aloud. Claude first rewrites its takeaways and summary
as a script for the ear (`prompts/spoken_script_prompt.md`): bullet points become
connected sentences, page-only artefacts like link text and "see below" go, and
abbreviations are written the way they are said — "G P A I" letter by letter,
COVID and the REF as words. Reading the note verbatim instead turns a bulleted
list into a run-on sentence, which is why the rewrite exists. When the Claude
call fails — hitting a session limit is the usual reason — the note is left
without audio and the next backfill run fills the gap, rather than keeping a
permanent recording of the bullets.

The script is synthesised to a mono 32 kbps MP3 in `Attachments/`, embedded
directly under the note's title so the player sits at the top in Obsidian and on
the published page, and sent to Telegram as a voice message replying to the
confirmation.

Fish Audio S3 Pro reads the text through OpenRouter in the British voice "Briony".
It uses the free tier and moves to the paid version of the same voice, at about
$0.09 a note, when the free one fails. Kokoro 82M in `bm_george` is the last
resort. The voices are listed at the top of `local/tts.py`. Set
`OPENROUTER_API_KEY` to switch speech on; without the key, notes are saved
silently.

Long scripts are split between paragraphs into requests of up to 2,000
characters, then joined and re-encoded. Every response is checked with ffprobe
before it is kept: these endpoints answer HTTP 200 with error bodies and raw PCM
often enough that trusting the status code produces silent files.

To narrate notes that were saved before this existed:

```sh
PATH="$HOME/.local/bin:$PATH" .venv/bin/python local/backfill_audio.py [--limit N] [--dry-run] [--force]
```

The `PATH` prefix matters: the rewrite shells out to `claude`, which is not on
the PATH of a non-login shell. `--force` re-narrates notes that already have
audio, which is what to use after changing the script prompt.

It works newest first, skips notes whose audio already exists, and can be stopped
and restarted. Its pacing stays inside the free tier's 20 requests a minute. Notes
the free tier refuses move to the paid voice at about $0.09 each, so use `--limit`
on long runs.

### Bot Commands

| Command | Effect |
|---------|--------|
| `/save` | Process current session immediately |
| `/clear` | Discard current session |
| `/find <query>` | Search vault notes by semantic similarity |
| `/ask <question>` | RAG query across vault notes — synthesised answer with [[citations]] |
| `/revisit [topic]` | Revisit a saved note with guided spaced-repetition reflection |
| `/reflect` | Manage reflection chains (`list`, `trigger`, `pause`, `resume`, `schedule`, `add`, `remove`) |
| `/help` | Show command list |

### Todo Inbox

Send a message starting with `todo:`, `to do:`, `task:`, or `reminder:` to append a task directly to your todo inbox — no Claude invocation, no note created. Voice notes with these openers work too.

### Spaced-Repetition Revisits

`/revisit` selects a note using spaced-repetition scheduling (intervals: 7d → 21d → 60d → 180d → 365d), shows its key takeaways alongside semantically related notes and **2–3 generated questions/provocations**, and asks for your current thoughts. Your reply is saved as a reflection note. Also runs automatically on Tuesday and Thursday mornings.

The Telegram prompt shares GitHub Pages links for the note **and** every connected note, so anything can be opened on the phone.

#### How the questions are generated (continuous-reflection pipeline)

The provocations are written by an LLM (`claude --print`) from a **bounded, semantically-selected** context — never a scan of the whole vault, so it stays fast and cheap as the vault grows:

- **The note itself** — "why saved" + key takeaways.
- **Connected saved notes** — top 3 by embedding similarity, as excerpts.
- **Your own past reflections** — *all* previous revisits of this same note (in full, so the model builds forward from where you left off rather than repeating), plus the 3 nearest related reflections (weekly-wins / week-ahead / recording-takeaways / other revisits), in full.

The prompt instructs the model to ground every question in something concrete and name its source (a claim in the note, a tension with a connected note, or something *you* wrote in a past reflection). Tools are disabled (`--tools ""`) — the model reasons only over the curated context.

Config (`local/revisit.py`):

- **Model:** the newest Claude Opus, through the `opus` alias (Opus was chosen over Haiku/Sonnet after side-by-side testing — sharper, more incisive questions and, for this single-shot use, faster and only twice a week so cost is negligible).
- **Context growth:** bounded by the note's own revisit count. Every revisit is always included in full — none are dropped. When a note passes **5** revisits a log line flags it (`consider summarising older ones`); summarise-and-cache of old revisits is a planned optimisation for that case.
- Prompt template: `prompts/reflections/revisit_provocations_prompt.md`.

### Scheduled Reflection Chains

Prompts sent via Telegram on a schedule to encourage regular reflection. Replies are lightly edited by Claude Haiku (preserving your voice) and saved to `Reflections/`.

| Chain | Schedule | Purpose |
|-------|----------|---------|
| Weekly Wins | Friday 18:00 | Celebrate wins, referencing week-ahead goals |
| Recording Takeaways | Saturday 09:00 | Reflect on resources saved since last Saturday |
| Week Ahead Planning | Sunday 18:00 | Set priorities for the coming week |
| Note Revisit | Tue & Thu 10:00 | Spaced-repetition note revisiting |

Manage via `/reflect list`, `/reflect pause <id>`, `/reflect trigger <id>`, etc.

### Knowledge Wiki

The scripts named `wiki_*.py` build a wiki from the full texts behind your saved notes,
in `wiki/` in the vault. It has one page per source and one per topic, where a topic page
says what the sources agree on and where they differ. `wiki/CLAUDE.md` in the vault holds
the rules.

```sh
export PATH="$HOME/.local/bin:$PATH"
.venv/bin/python local/wiki_update.py             # add every saved note that is not in yet
.venv/bin/python local/wiki_ingest.py <slug>      # add one source staged by wiki_fetch.py
.venv/bin/python local/wiki_query.py "<question>" # answer a question from the wiki
```

Claude Opus writes. GPT Sol, through Codex, then checks each new or edited page against the
full sources, and a correction goes in only if the passage it quotes is in the source.
Anything else becomes a visible warning on the page. Nothing is published unless
`wiki_lint.py` passes.

`wiki_update.py` is meant for a weekly timer. With `--notify` it sends a Telegram message
when it added something or something went wrong. Sources that fail stay queued for the next
run, and two failures in a row end the run, as that usually means a usage limit.

### GitHub Pages (Optional)

Each saved note is rendered as a standalone HTML page with UUID-based URLs, deployed to a private GitHub repo. Mobile-friendly reading with no public listing.

---

## File Structure

```
claude_knowledge/
├── local/
│   ├── poller.py           # Main loop: poll, group sessions, invoke Claude
│   ├── media.py            # Voice (OpenRouter), URL (Jina), PDF, image handlers
│   ├── pages.py            # Render notes to HTML, publish to GitHub Pages
│   ├── tts.py              # Read a note aloud (Fish Audio S3 Pro, Kokoro fallback)
│   ├── backfill_audio.py   # One-off: narrate notes saved before tts.py existed
│   ├── reflections.py      # Scheduled reflection chains (config, send, process)
│   ├── revisit.py          # Spaced-repetition note revisiting (/revisit command)
│   ├── search.py           # Semantic search over the headless vault index
│   ├── reindex.py          # Headless re-embedding → local/vault_index.json
│   ├── config.py           # Pydantic settings from .env
│   ├── vault_index.json    # Note embeddings — auto-built by reindex.py, gitignored
│   └── state.json          # Persisted offset — auto-created, gitignored
├── reflections/
│   └── config.json         # Reflection chain definitions (schedules, prompts)
├── prompts/
│   ├── note_prompt.md      # Claude CLI prompt template for note creation
│   ├── ask_prompt.md       # Claude CLI prompt template for /ask RAG queries
│   └── reflections/        # Prompt templates for reflection chains
├── templates/
│   └── note.html           # Jinja2 template for rendered HTML notes
├── scripts/
│   └── backfill_pages.py   # One-off: render all existing notes to Pages
├── com.user.obsidian-bridge.plist    # launchd daemon for the poller
├── com.user.obsidian-reindex.plist   # launchd daemon for headless re-embedding
├── install_launchd.sh      # Substitutes paths and loads the plist
├── requirements.txt
├── .env.example
└── README.md
```

---

## Setup

### 1. Create a Telegram bot

1. Message [@BotFather](https://t.me/BotFather) → `/newbot`
2. Save the bot token

### 2. Get your Telegram user ID

Send `/start` to [@userinfobot](https://t.me/userinfobot).

### 3. Install dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 4. Configure

```bash
cp .env.example .env
# Fill in: TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USER_ID, OPENROUTER_API_KEY,
#          JINA_API_KEY, OBSIDIAN_VAULT_PATH
```

### 5. Semantic index (headless re-embedding)

Semantic search (`/find`, `/ask`, and related-note linking) runs on a local
`TaylorAI/bge-micro-v2` ONNX index that the bridge owns:
`local/vault_index.json`, built by `local/reindex.py`. The same embed function
serves both stored notes and live queries, so the two vector spaces match by
construction. The ONNX model (~69 MB) downloads automatically on first use.

```bash
.venv/bin/python local/reindex.py          # incremental — only changed notes
.venv/bin/python local/reindex.py --full    # re-embed the whole vault
```

`reindex.py` indexes curated markdown only — it skips `Attachments/`, `.trash`,
`.smart-env`, and other hidden/system dirs, and notes under 200 chars. Each note
is embedded as `title + body` (frontmatter stripped), truncated to the model's
512-token window.

> **Why not Smart Connections?** The original bridge read the [Smart
> Connections](https://github.com/brianpetro/obsidian-smart-connections) plugin's
> `.smart-env/` embeddings, but that plugin only re-embeds while Obsidian is open
> on the desktop — so for a headless workflow the index goes stale. `reindex.py`
> on a schedule (step 8) keeps it current with no Obsidian involvement.
> `load_source_embeddings` still falls back to `.smart-env/*.ajson` if the
> headless index is absent.

### 6. Test manually

```bash
source .venv/bin/activate
python local/poller.py
```

Send a URL to your bot. After 90 seconds (or after sending `/save`), run again and check your vault.

### 7. GitHub Pages (optional)

Renders each saved note as a standalone HTML page with UUID-based URLs, deployed via GitHub Actions to a private repo.

1. **Create a private GitHub repo** (e.g. `knowledge-pages`):
   ```bash
   gh repo create knowledge-pages --private --clone ~/Sites/knowledge-pages
   cd ~/Sites/knowledge-pages
   git checkout -b main 2>/dev/null
   touch .nojekyll
   ```

2. **Add the GitHub Actions workflow** (`.github/workflows/deploy.yml`):
   ```bash
   mkdir -p .github/workflows
   ```
   Create `.github/workflows/deploy.yml`:
   ```yaml
   name: Deploy to GitHub Pages
   on:
     push:
       branches: [main]
   permissions:
     contents: read
     pages: write
     id-token: write
   concurrency:
     group: pages
     cancel-in-progress: false
   jobs:
     deploy:
       runs-on: ubuntu-latest
       environment:
         name: github-pages
         url: ${{ steps.deployment.outputs.page_url }}
       steps:
         - uses: actions/checkout@v4
         - uses: actions/configure-pages@v5
         - uses: actions/upload-pages-artifact@v3
           with:
             path: .
         - id: deployment
           uses: actions/deploy-pages@v4
   ```

3. **Push and enable Pages**:
   ```bash
   git add -A && git commit -m "Initial setup" && git push -u origin main
   ```
   Then enable Pages via the API (or in repo Settings > Pages > Source: GitHub Actions):
   ```bash
   gh api repos/<USER>/knowledge-pages/pages -X PUT \
     --input - <<< '{"build_type":"workflow","source":{"branch":"main","path":"/"}}'
   ```

4. **Configure the bridge** — add to `.env`:
   ```
   PAGES_REPO_PATH=/Users/you/Sites/knowledge-pages
   PAGES_BASE_URL=https://<user>.github.io/knowledge-pages
   ```

Once configured, each new note is automatically rendered, committed, and pushed. The Telegram reply includes the page URL plus a short preview.

**Security:** The repo is private. Pages are publicly accessible but URLs are 12-character random hex slugs with no index or listing page, plus `<meta name="robots" content="noindex, nofollow">` on every page.

### 8. Install launchd daemons

**Poller** (every 2 minutes, logs to `~/Library/Logs/obsidian-bridge.log`):

```bash
bash install_launchd.sh
```

**Headless re-embedding** (every 15 minutes, logs to
`~/Library/Logs/obsidian-reindex.log`) — keeps `vault_index.json` current so
search works without opening Obsidian. Substitute paths in
`com.user.obsidian-reindex.plist` (`REPLACE_WITH_VENV_PYTHON`,
`REPLACE_WITH_ABSOLUTE_PATH`, `REPLACE_WITH_USERNAME`) into
`~/Library/LaunchAgents/` and load it:

```bash
sed -e "s|REPLACE_WITH_ABSOLUTE_PATH|$(pwd)|g" \
    -e "s|REPLACE_WITH_USERNAME|$(whoami)|g" \
    -e "s|REPLACE_WITH_VENV_PYTHON|$(pwd)/.venv/bin/python|g" \
    com.user.obsidian-reindex.plist > ~/Library/LaunchAgents/com.user.obsidian-reindex.plist
launchctl load ~/Library/LaunchAgents/com.user.obsidian-reindex.plist
```

To uninstall either daemon:
```bash
launchctl unload ~/Library/LaunchAgents/com.user.obsidian-bridge.plist   # or -reindex
rm ~/Library/LaunchAgents/com.user.obsidian-bridge.plist
```

---

## Security

`TELEGRAM_ALLOWED_USER_ID` in `.env` ensures only your messages are processed. All other senders are silently ignored.

## Troubleshooting

**`ModuleNotFoundError`**: Run with `.venv/bin/python local/poller.py` or activate the venv first.

**Another poller holds the lock**: Check for a running service or manual poller. The OS releases the lock when that process exits. Leave `local/poller.lock` in place.

**`SAVED:` line missing from Claude output**: The poller handles this gracefully — it sends the LLM response to Telegram and advances the offset. Check `OBSIDIAN_VAULT_PATH` exists and `OBSIDIAN_RESOURCE_FOLDER` subfolder is writable.

**No updates found**: Verify you're messaging the right bot (`/getMe` returns the bot username). Updates older than 24h are dropped by Telegram.

---

## Potential Extensions

- **Duplicate detection** — `source_id` (SHA-256) is already in frontmatter; add a pre-check before creating a new note
- **Reading queue** — `/next` and `/queue` commands for notes tagged `reading-list`
- **Voice summaries** — TTS-based audio briefs of recent notes for on-the-go listening
