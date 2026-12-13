# Ridge Finance

Project, labour and payment tracker for a fence and deck construction business.
The design is in [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md).

## Run it locally

Needs Python 3.12 and the packages in `requirements.txt`.

```powershell
python -m pip install -r requirements-dev.txt
```

```powershell
python -m uvicorn app.main:app --port 8000
```

Then open http://localhost:8000.

The database is a single SQLite file at `data/ridge.db`. Delete the `data` folder to start again from nothing.

To try things without touching that data, point the app at another folder first, for example `data-scratch`:

```powershell
$env:RIDGE_DATA_DIR = "data-scratch"; python -m uvicorn app.main:app --port 8001
```

### Login

```powershell
python -m app.cli init-user
```

This asks for a password (at least 14 characters) and creates the user `owner`.
For local development only, a password set as `RIDGE_INIT_PASSWORD` in `.env` is used instead of asking.

```powershell
python -m app.cli set-password
```

### Sample data

```powershell
python -m app.cli seed-demo
```

Adds sample projects, workers, suppliers, expenses and payments to an empty database.

### Tests

```powershell
python -m pytest tests
```

## What is built

- Login with a password, server-side sessions, CSRF protection, lockout after five failures
- Home: Fences and Other projects cards, client payments added up across all projects with a bar per project, what is owed to workers and suppliers, today's crew
- Fence projects as a single house or multiple houses; other projects
- Each project has four tabs: Overview, Finance, Expenses, Labour
- Finance tab: add a client payment with a note, see every payment with its note and the running total, change the agreed price
- Add a client payment from Home by choosing the project
- Change a saved payment (from a client, to a worker, to a supplier): a new amount, date or method needs a reason, which is kept under the payment with the old and new figures
- A confirmation dialog before every entry that sets or changes an amount
- Multiple-house projects: a house-by-house Finance table in house-number order, with each house's customer, agreed price, received, pending, and a row to add its next payment; cost and profit per house
- Changing a saved expense's amount needs a reason, kept under the expense
- Quotes: tick categories, type quantities and prices, totals add up as you type; a saved quote is shown on screen as it prints (in any browser, no PDF viewer needed) and downloads as a PDF in the business's own layout
- Two quote layouts, chosen per quote: the project format (project total, a table per category) and the fence format (a "For" block, one table headed "Your cost", then the total)
- HST as a tick box on each quote, on either layout, worked out in dollars on both; the rate is a setting and a saved quote keeps its own
- Every quote gets a number no other quote has; the list can be searched by number, address, city or customer
- Comments per category: a quote's comments are filled in from the categories ticked on it (a category's own list, or the usual comments when it has none), and can still be changed on the quote
- Quote settings: company details, logo, HST rate, usual comments, and the categories quotes are built from, each with its items and its own comments
- Expenses per project, per house or general; paid now or on a supplier's account; returns; duplicate warning; void with a reason
- Weekly labour schedule: plan, copy last week, confirm each day as full, half or absent
- Workers with day rates, pay earned, payments and balance
- Suppliers with purchases on account, payments and balance
- Reports for any period, CSV exports, print styles
- Settings: business name, expense categories, password, active sessions
- Download full backup from Settings: one zip, protected with a backup password (AES-256), holding the database, uploaded files and spreadsheets of every expense, work day and payment
- An audit record of every change
- A handover command that clears everything entered while testing and keeps the set-up (business name, expense categories, quote settings, logo); the old database is kept beside the new one
- Everything for the server, in `deploy/`: device certificates for three devices, server setup, deploys with automatic roll-back, the nightly encrypted backup to Spaces, restore, and a heartbeat

## Putting it on the server

[DEPLOY.md](DEPLOY.md) is the step-by-step guide. In short, from this laptop:

```powershell
.\deploy\device-cert.ps1 new "Office laptop"
```

```powershell
.\deploy\push.ps1 setup
```

The setup, a deploy, the nightly backup and a restore have all been run on the real droplet.
Still to be confirmed there: a device opening the site in a browser, which waits for the
address to exist in DNS.

## Not built yet

- Receipt photos
- Audit log screen (changes are recorded, but there is no page to read them)
- The 12-month chart on Home
- Tests and a dependency audit that run by themselves on GitHub at every change (the design's GitHub Actions step); `push.ps1` runs the tests on the laptop before each deploy instead

## Quote font

Quote PDFs are set in Century Gothic where the computer has it (Windows with Office does).
Elsewhere they use a free font of the same design, TeX Gyre Adventor. On the server install it with:

```
sudo apt install fonts-texgyre
```

With neither present the PDF falls back to Helvetica. Settings > Quotes shows which font is in use.

## When the tables change

An existing database is upgraded automatically the next time the app starts. The steps are in
`app/migrations.py`. Before running any, the app copies the database beside itself, for example
`data/ridge.db.before-step-2`, so the earlier state can always be put back.

## Everything is first-party and local

The stylesheet, script and icon in `app/static` are written for this app. Nothing is loaded
from a CDN or any other site, and the pages work with JavaScript turned off. On the server,
Python packages install into a virtual environment and SQLite ships inside Python, so there
is no database server, no Docker and no managed service.

## Python packages on the server

`requirements.txt` names what the app needs. The server installs from
`deploy/server/requirements.lock` instead: the same packages with every dependency pinned to
the version the tests ran with, each checked against its hash. After changing
`requirements.txt`, run the tests, then rebuild the lock:

```powershell
python deploy\make-lock.py
```
