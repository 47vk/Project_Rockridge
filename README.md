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
- Home: Fences and Other projects cards, client payments added up across all projects with a bar per project, cash in hand and the Digital balance, what is owed to workers and suppliers, today's crew
- Fence projects as a single house or multiple houses; other projects
- Each project has four tabs: Overview, Finance, Expenses, Labour
- Finance tab: add a client payment with a note, see every payment with its note and the running total, change the agreed price
- Add a client payment from Home by choosing the project
- Change a saved payment (from a client, to a worker, to a supplier): a new amount, date or method needs a reason, which is kept under the payment with the old and new figures
- A confirmation dialog before every entry that sets or changes an amount
- Multiple-house projects: a house-by-house Finance table in house-number order, with each house's customer, agreed price, received, pending, and a row to add its next payment; cost and profit per house
- Changing a saved expense's amount, date or how it was paid needs a reason, kept under the expense with what it was and what it became
- Quotes: tick categories, type quantities and prices, totals add up as you type; a saved quote is shown on screen as it prints (in any browser, no PDF viewer needed) and downloads as a PDF in the business's own layout
- Two quote layouts, chosen per quote: the project format (project total, a table per category) and the fence format (a "For" block, one table headed "Your cost", then the total)
- HST as a tick box on each quote, on either layout, worked out in dollars on both; the rate is a setting and a saved quote keeps its own
- Every quote gets a number no other quote has; the list can be searched by number, address, city or customer
- The customer's name and the subtotal, tax and total print in bold on quotes and invoices
- Address suggestions on the quote and invoice forms, from addresses and job names already in the system (earlier quotes, invoices and projects); nothing is sent to any outside address service
- Comments per category: a quote's comments are filled in from the categories ticked on it (a category's own list, or the usual comments when it has none), and can still be changed on the quote
- Quote and invoice settings: company details, logo, HST rate, usual comments, and the categories quotes and invoices are built from, each with its items and its own comments
- Invoices, in the business's own invoice layout: written on the quote form or filled in from a quote with Make an invoice; headed INVOICE with the HST/GST number, an optional note under the total, no comments page
- Invoice details set once in Settings and used until changed: HST/GST number, next invoice number, usual note
- Invoices have their own number series, and a number is never given to a second invoice, even after one is deleted
- A Paid / Unpaid mark on each invoice, with the unpaid total on the list. An invoice is a document only: the mark records no payment and no balance changes; client payments stay on the project's Finance tab
- Deleting an invoice needs a reason and leaves a line in the history
- Expenses per project, per house or general; paid now or on a supplier's account; returns; duplicate warning; void with a reason
- Weekly labour schedule: plan, copy last week, confirm each day as full, half or absent
- Workers with day rates, pay earned, payments and balance
- A month calendar on each worker's page: scheduled days (blue), worked days waiting for payment (amber) and paid days (green), with the month's totals; tapping a date lists the project, the pay and the payment that paid it
- Paid days are ticked by the owner when recording a payment to a worker, and can be changed on the payment later. A day is paid only because a recorded payment's money is against it, so the calendar always agrees with the balance owed; voiding or deleting a payment puts its days back to pending
- The line under the sales tax on an invoice, above the total
- Banking: two cards, Cash and Digital, and what is owed on the credit card. Every payment and expense paid at once is counted there by itself, by how it was paid; nothing is copied, so changing, voiding or deleting an entry changes Banking too
- "How it was paid" is required on every payment and every expense paid at once, with direct deposit, debit card and credit card added. A credit card purchase is owed on the card; paying the card's bill is what takes the money out of Digital
- Each Banking page: the balance, money in and out by month, where it went, every transaction with the balance after it, a period filter and a spreadsheet download
- Deposits, withdrawals and money moved between Cash and Digital are added by hand on the Banking pages, with the same change, void and delete rules as other money entries
- Banking counts from a start date set in Settings. Cash and Digital start at zero that day; the credit card starts from what it owed that day, entered beside the start date. A cash payment for more than the cash in hand is saved and the page warns; older entries that do not say how they were paid are listed to be sorted
- A payment or an expense is dated today or earlier. An amount takes a point for the cents: one typed with a comma for the cents is refused, not read as a hundred times more. A refused entry comes back on its page with what was typed still in the form
- A number is never given to a second entry after the first is deleted, so a Void, Delete or Change button left open on another device cannot reach a different entry
- Suppliers with purchases on account, payments and balance
- Reports for any period, CSV exports, print styles
- Settings: business name, the day Banking counts from and what the credit card owed that day (each change is kept with the old and new value), expense categories, password, active sessions
- Download full backup from Settings: one zip, protected with a backup password (AES-256), holding the database, uploaded files and spreadsheets of every expense, work day, payment and Banking entry made by hand
- Delete, beside Void: an expense, payment or confirmed work day with a reason, the alert saying what it changes
- Deleting a project, house, worker or supplier never removes money that involves someone else: a project's expenses and confirmed work days are kept and moved to General, a house's payments wait to be given to another house, and a project with client payments, or a worker or supplier with money entries, cannot be deleted until those are dealt with. A page shows what would happen first, and the name is typed to confirm
- A History page of everything deleted: what it was, when, from which device and why. The entries are gone; the history of them is kept and cannot be changed
- An audit record of every change
- A handover command that clears everything entered while testing and keeps the set-up (business name, expense categories, quote and invoice settings, logo); the old database is kept beside the new one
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
A Windows laptop and a Mac have each opened the site with their device certificates, and a
request without one is refused. Not yet tried: a phone.

## Not built yet

- Receipt photos
- A screen for the rest of the audit record (changes other than deletions are recorded, but there is no page to read them)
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
`data/ridge.db.before-step-2`, so the earlier state can always be put back. If a file of that name
is already there and holds a different database, the new copy is kept beside it with the time
added to its name.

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
