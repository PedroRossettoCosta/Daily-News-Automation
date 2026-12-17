# Daily News Automation

A personal morning newspaper in your inbox. Every day it reads the news feeds you choose, asks an AI tool
to pick and summarize what matters to *you*, and emails you a clean, phone-friendly digest.

- **Your topics, your words.** You describe what you care about in plain language ("Rio politics, explain who
  people are, stay neutral"), and the AI filters for that.
- **Any AI tool.** A free local model through Ollama, Claude Code, OpenAI or Gemini through the `llm` tool, or
  any command-line tool that reads a prompt and prints an answer.
- **No made-up links.** The AI picks articles by their number in the list, and the script fills in the real link.
- **Nothing to install but Python.** Standard library only: no packages, no server, no database.
- **Once a day, even if your computer was off.** It catches up the next time you turn the computer on.

The email design is called *Calçadão*, after Rio de Janeiro's Copacabana promenade: its black-and-white wave
is the masthead, and each topic is a coloured, numbered "line" like a metro map.

## How it works

```
your RSS feeds ──> recent articles ──> your AI tool picks & summarizes ──> links checked ──> HTML email
   (topics.md)       (last 36 hours)        (ai_command in config.json)                      (any SMTP server)
```

## Setup

You need **Python 3.10 or newer** ([python.org](https://www.python.org/downloads/)) and one AI command-line tool.

### 1. Get the code

```bash
git clone https://github.com/PedroRossettoCosta/Daily-News-Automation.git
cd Daily-News-Automation
```

Or download the ZIP from GitHub (green **Code** button) and unzip it.

### 2. Create your config

Copy `config.example.json` to `config.json` and edit it:

| Setting | What it does |
|---|---|
| `digest_name` | The name at the top of the email and in the subject |
| `language` | The language the digest is written in (feeds can be in any language) |
| `keep_article_language` | `true` writes each story in its article's language instead of translating |
| `ai_provider` | `"command"` (default) or `"ollama"` (see step 3) |
| `ai_command` | The AI tool to run (see step 3) |
| `earliest_hour` | Don't send before this hour (0-23). Useful with hourly schedulers (step 6) |
| `email.to` | Where the digest is sent |
| `email.username` | The account that sends it |
| `email.smtp_host`, `email.smtp_port` | Your email provider's SMTP server (Gmail: `smtp.gmail.com`, `465`) |

### 3. Choose your AI tool

**Option A: a free local model with [Ollama](https://ollama.com)** (no API costs, runs on your computer).
Install Ollama, pull a model (`ollama pull qwen3:4b`), and add to `config.json`:

```json
"ai_provider": "ollama",
"ollama": { "model": "qwen3:4b", "num_ctx": 24576, "max_candidates_per_topic": 40 },
"fallback_to_command": true
```

The script sends one topic at a time with a fixed JSON format, which keeps small models reliable, and starts
`ollama serve` itself if Ollama isn't running. A 4B model takes about a minute on an 8 GB graphics card. Expect
plainer writing than a big cloud model, and check that numbers in summaries match the articles. With
`fallback_to_command`, a day where Ollama fails uses `ai_command` instead, so you never miss a digest.

**Option B: any command-line AI tool** (`"ai_provider": "command"`, the default). `ai_command` is the command as a
list; the script sends the prompt on standard input and reads the answer from standard output:

| Tool | `ai_command` | Notes |
|---|---|---|
| [Claude Code](https://claude.com/claude-code) | `["claude", "-p", "--output-format", "text"]` | Uses your Claude login. Best results in our testing. |
| [`llm`](https://llm.datasette.io) (OpenAI, Gemini, ...) | `["llm", "-m", "<model name>"]` | Run `llm keys set openai` (or install a plugin such as `llm-gemini`) first. |

Any other tool works if it reads the prompt from standard input and prints the answer. If a scheduler can't find
the tool, use its full path (for example `"/usr/local/bin/claude"`).

### 4. Pick your topics

Run the script once (step 5) and it creates `topics.md` from `topics.example.md`, or copy it yourself.
Each `## heading` is a topic, the text under it says what you care about, and each `- https://...` line is a feed.
Write the interests like you'd brief a person: what to include, what to skip, how much context you want.

### 5. Set up email and test

1. **Gmail:** turn on 2-Step Verification, then create an app password at
   <https://myaccount.google.com/apppasswords>. Other providers: use your SMTP password or app password.
2. Save that password in a file named `email_password.txt` in this folder. It's in `.gitignore`, so it never
   gets committed. Keep it private.
3. Test it:

```bash
python daily_news.py --dry-run             # fetch the feeds only: are they working?
python daily_news.py --no-email --preview  # build the digest and open it in your browser
python daily_news.py --rerender            # send that same digest by email (no new AI call)
```

`run.log` records every run, so check it first when something goes wrong.

### 6. Run it every day

The script sends **at most one digest a day**: once today's is sent, later runs do nothing. So it's safe to run
it often, and you'll still get it on days your computer was off at the scheduled time.

**Windows** (PowerShell, from this folder). Runs at 7:00, or 2 minutes after you sign in if 7:00 was missed:

```powershell
$py = (Get-Command python).Source -replace 'python.exe$', 'pythonw.exe'
$action = New-ScheduledTaskAction -Execute $py -Argument "`"$PWD\daily_news.py`"" -WorkingDirectory $PWD
$daily = New-ScheduledTaskTrigger -Daily -At 7:00am
$logon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; $logon.Delay = "PT2M"
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName DailyNewsDigest -Action $action -Trigger $daily,$logon -Settings $settings
```

**macOS / Linux** (cron). Set `"earliest_hour": 7` in `config.json`, then run `crontab -e` and add:

```cron
0 * * * * cd /path/to/Daily-News-Automation && /usr/bin/env python3 daily_news.py
```

It tries every hour, and the first run after 7:00 sends the digest.

Your computer has to be on and online, and for Windows you need to be signed in.

## Options

| Command | What it does |
|---|---|
| `python daily_news.py` | Normal daily run (skips if today's digest was already sent) |
| `--dry-run` | Fetch feeds and show counts only |
| `--no-email` | Build everything but don't send |
| `--preview` | Open the HTML in your browser |
| `--force` | Build a fresh digest even if today's was already sent |
| `--rerender` | Redraw and resend today's digest from the saved stories, with no new AI call |

## Customizing the look

The email's design lives in `render.py`: colours, fonts and layout. Email apps limit what HTML can do (Gmail
strips web fonts, scripts and animation), so the design sticks to what Gmail, Outlook and Apple Mail all show.
The masthead wave (`wave.png`) is drawn by the script itself; delete it to regenerate it.

## Privacy

Everything runs on your computer. Your topics and articles go only to the AI tool you configure. The email
password stays in a local file. The script keeps the last 7 digests in `sent/` and a list of seen article links
in `seen.json`, so you don't get the same story twice.

## License

[MIT](LICENSE). Use it, change it and share it.
