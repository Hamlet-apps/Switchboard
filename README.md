# Switchboard

Switchboard wires [Hamlet](https://github.com/Hamlet-apps) buildings together. When something
happens in one building (a volunteer levels up in Town Hall), a workflow puts the call
through to the others (Pavilion issues them a bigger meal card). It is a small, no-code
workflow builder that already knows every Hamlet app: each building publishes what it can
send and do, and Switchboard turns that into steps you pick from a list.

Free, open source and self-hosted, like the rest of the village.

## What it does

- **Workflows**: a trigger, then steps you wire together on a canvas. Drag from a step's
  output to another step to connect them, drag steps where you like, or press Tidy. Triggers are a
  building's event, a schedule, a private webhook URL, a button, or "a workflow failed".
  Steps look something up in a building, do something there, or send an HTTP request to
  anything else. Four logic steps steer a run: **Filter** (only continue if a condition is
  true), **If** (a True branch and a False branch), **Switch** (one branch per case, plus
  Otherwise) and **For each** (its steps run once for every item of a list, such as the
  people a lookup found, then the workflow carries on). Each of those ways out is an output you wire to whatever should happen next,
  and two wires can lead to the same step. **Stop with an error** ends a run as failed with
  your message.
- **Conversations**: with Post Office connected, a workflow can start from a Telegram command
  and talk back in the chat: reply, **send buttons and wait for a choice** (each button is an
  output on the canvas, and "No answer" is one too), or **ask a question and wait for the
  answer**. A run that is waiting shows as "Waiting for an answer" in Runs and carries on by
  itself when the person answers.
- **Helper steps**: *Data* steps convert a value (to a number, a whole number, text, or yes/no),
  calculate, change text, and **Set fields** (make new fields from earlier ones). *Date and
  time* steps change a date (add or take away minutes to years), format it, and count the time
  between two dates.
- **When a step doesn't work**: it stops the workflow, or, if you choose, the run carries on
  from the step's **Error** output with the error message, so you can tell someone.
- **When a workflow fails**: a workflow whose trigger is "A workflow failed" hears about it.
  Each workflow's details (next to its name in the builder) say which one: every such
  workflow, one you pick, or none. The details also hold its name and description.
- **Fields, not code**: every step shows the data that flows into it from the steps wired
  before it. Drag a field into a setting. When you need more, type `{{` to write an
  expression, like `{{ price.toNumber() * 2 }}` or `{{ level >= 3 ? "Gold" : "Silver" }}`,
  with fields dropped into it; the result shows under the setting as you type.
- **Recipes**: ready-made workflows you switch on, such as *Staff card by volunteer level*
  and *Sync shifts to time clock*.
- **Runs**: a plain log of every call: what started it, what each step sent and got back,
  where it stopped. Failed runs can be retried from the step that failed, and nothing is
  done twice (every action carries an idempotency key).
- **Buildings**: connect a building by typing its address and approving there. No keys to copy.

## Running it

Python 3.12 or newer.

```sh
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python manage.py migrate
.venv/bin/python manage.py runserver
```

Open http://127.0.0.1:8000/. The first visit asks for your organization's name and makes the
first login. Then go to **Buildings** and type the address of your Town Hall, Pavilion or Post Office.

```sh
.venv/bin/python manage.py test          # the test suite (buildings are faked)
.venv/bin/python manage.py runworker     # only when SWITCHBOARD_WORKER=off
.venv/bin/python manage.py changepassword <username>   # if everyone is locked out
```

## Deploying

`nixpacks.toml` builds and starts it with gunicorn. Set these (see `.env.example`):

| Variable | What it does |
| --- | --- |
| `ENVIRONMENT=production` | Turns DEBUG off, sends plain http to https, and makes `SECRET_KEY`, `DATABASE_URL` and `ALLOWED_HOSTS` required |
| `SECRET_KEY` | Long random text. It also encrypts the building keys and secrets Switchboard stores, so changing it means reconnecting buildings and re-entering secrets |
| `DATABASE_URL` | Postgres connection string. Required in production: a host's disk is often wiped on every deploy. To keep SQLite on purpose, give it a path on a disk that lasts (`sqlite:////data/switchboard.sqlite3`) |
| `ALLOWED_HOSTS` | Comma-separated host names, e.g. `switchboard.example.org` |
| `HTTPS_REDIRECT` | `off` only if the proxy in front doesn't send `X-Forwarded-Proto`. `/healthz` is never redirected |
| `HSTS_SECONDS` | How long browsers remember to use https (default 3600). Raise it once https is settled |
| `SWITCHBOARD_WORKER` | `off` if you run `manage.py runworker` as its own process. By default each web process runs workflows on a background thread |

Python is pinned in `.python-version`. Server errors and the worker's problems are written to the
process output. After 10 wrong passwords for one username, sign-in pauses for that username for 15
minutes.

Buildings must be able to reach Switchboard (they POST events to it) and Switchboard must be
able to reach them, so both need addresses the other can open.

## How buildings plug in

[docs/PROTOCOL.md](docs/PROTOCOL.md) is the whole contract: a manifest at
`/.well-known/switchboard`, an approve-in-the-browser handshake, signed event webhooks and
bearer-key actions with idempotency keys. Anything that speaks it shows up in the builder;
Switchboard has no code for any particular building.

Until the village has shared accounts, people are matched between buildings by email.

## Not built yet

Workflow versions, a recipe gallery
shared between organizations, and per-connection scopes (a connection can use every action
its building offers).
