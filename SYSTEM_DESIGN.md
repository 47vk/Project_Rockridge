# Ridge Finance: System Design

Dec 8, 2026 · @KAKRAN

## Summary

Ridge Finance is a project tracker for a construction business that builds fences, decks and similar work. It records what each project costs in materials and labour, who is scheduled to work where, and what has been paid to workers and suppliers and received from customers. It is one FastAPI process over a SQLite file, behind Caddy on the $6 DigitalOcean droplet. Only three devices holding a client certificate can connect. A nightly encrypted backup goes to DigitalOcean Spaces, and a full encrypted backup can be downloaded from Settings at any time.

| Decision | Choice |
| --- | --- |
| Purpose | Track project costs, labour and payments; not a tax or payroll system |
| Projects | Two sections: Fences (single house or multiple houses) and Other projects |
| Multiple houses | Each house has its own customer, agreed price and payments; costs are shared out to give a profit per house |
| Expenses | Manual entry with optional receipt photo, per project or general, with a duplicate warning |
| Labour | Weekly plan per worker, confirmed as full day, half day or absent; pay by day rate |
| Payments | To workers, to suppliers on account, and from customers, each with a running balance |
| Users | One owner login shared across three devices; workers do not log in |
| Currency | CAD only; amounts entered as the total paid, tax included |
| Access | Your subdomain, limited to three devices by client certificate, plus a password |
| Devices | Desktop and phone (responsive) |
| Backups | Nightly encrypted copy to DigitalOcean Spaces, kept 14 days; encrypted download on demand |
| Database | SQLite |
| UI | Server-rendered pages with one small first-party script; red, white and black |
| Install | Everything runs natively on the droplet: no Docker, no managed database, no CDN |
| Domain | Subdomain of your existing domain |

## Tech stack

Every component is chosen to run in one process on one small server, with nothing to keep in sync and nothing extra listening on the network.

| Layer | Choice | Why |
| --- | --- | --- |
| OS | Ubuntu 24.04 LTS | Supported until 2029, automatic security updates |
| Reverse proxy | Caddy 2, stock build | Automatic Let's Encrypt HTTPS, client-certificate check, security headers, \~20 MB RAM |
| App server | Uvicorn, 1 worker, on a Unix socket, run by systemd | One user needs no more; systemd restarts it on crash |
| Framework | FastAPI (Python 3.12) | Your preference; fast, typed, good validation via Pydantic |
| Templates | Jinja2, one hand-written stylesheet and one small script | Server-rendered pages, no JavaScript build step, no third-party frontend code, nothing loaded from a CDN |
| Database | SQLite 3 in WAL mode | ACID transactions, zero RAM overhead, a single file to back up |
| DB access | SQLAlchemy 2, with numbered upgrade steps | Typed queries; schema changes applied in order at start-up, after copying the database aside |
| Auth | Client certificate per device + Argon2id password | The device is one factor, the password the other; no 2FA app |
| Backups | Nightly SQLite backup, encrypted with age, uploaded to DigitalOcean Spaces | Encrypted before it leaves the server; one command to restore |
| Backup download | AES-256 zip built on demand (written by the app; AES from the `cryptography` package) | Opens with 7-Zip on any laptop; safe on a pendrive |
| Charts | SVG drawn by the server | Simple monthly chart on the home screen, with no chart library to ship or patch |
| Report PDFs | Print stylesheet, "Save as PDF" in the browser | Reports need no PDF library |
| Quote PDFs | fpdf2, drawn on the server | A quote must look the same every time, in the business's own layout and font, so it is drawn precisely rather than printed from a web page |
| Quote on screen | pypdfium2 turns each PDF page into a picture | The quote can be looked at in any browser, with or without a PDF viewer |

### Why SQLite instead of MongoDB

Money data needs strict schemas, exact decimal arithmetic and all-or-nothing writes; those are what relational databases are built for. MongoDB needs 300 MB or more of RAM on its own, which would use most of a small droplet, and adds a second service to secure and patch. SQLite runs inside the app, handles millions of rows easily, and a single user never hits its one-writer limit. If the app ever needs several users, the same SQLAlchemy models move to PostgreSQL with little change.

### Why server-rendered pages

A React or Vue app would add a build pipeline, an API layer to secure, and token handling in the browser. Server-rendered pages keep all logic and secrets on the server. One small script, written for this app, replaces just the changed part of a page (confirming a work day without a full reload); every form still works with JavaScript turned off. Pages are small, so they stay quick on a phone connection at a job site.

### Native install, no CDN

Everything is installed directly on the droplet. SQLite is part of Python and stores one file on the server's disk, so there is no database server to install, and no cloud database. Python packages install from PyPI into a virtual environment on the server. The stylesheet, script and icon are files in the app itself; the pages load nothing from any other site, and use the device's own fonts.

### Droplet size

The $6 droplet (1 GB RAM, 25 GB disk) is recommended: the app uses about 150 MB, leaving room for updates and Python package installs. The $4 droplet (512 MB) also works if you add a 1 GB swap file.

## Architecture

_(The architecture diagram is in the online version of this doc and is not included in this Markdown copy. It predates this revision and does not yet show the certificate check.)_

Every request enters through Caddy on port 443. Caddy completes the connection only for a browser that presents one of the three device certificates, then passes the request over a Unix socket to the single FastAPI process. The app reads and writes the SQLite file and receipt folder directly, with no network hop. Once a night a systemd timer copies the data, encrypts it and uploads it to Spaces, then pings Healthchecks.io so a missed backup raises an alert.

## Features and screens

The app answers three questions: what has each project cost, who is working where, and who is owed money. It also writes quotes. It is not a tax or payroll system: it does no HST calculations, no payroll deductions, no invoices, no stock control and no bank import. Keep giving receipts and statements to your accountant as you do now.

| Screen | What it does |
| --- | --- |
| Home | Two cards, Fences and Other projects. Client payments across all projects: total received so far, total agreed, total still owed, and one bar per project showing received against agreed. Below that: what is owed to workers and suppliers, today's crew, latest expenses, and a 12-month chart of money in and out |
| Add client payment | Reached from Home: choose the project, then the amount, date, how it was paid and a note |
| Project list | The projects in one section, active first, each with a bar of received against agreed; start a new project |
| Project | Four tabs. **Overview**: the six totals, houses, spending by category, labour by worker. **Finance**: received against the agreed price, a form to add a client payment with a note, every payment with its note and the running total, and how the project stands. For a multiple-house project the Finance tab is instead a table with one row per house, described below. **Expenses** and **Labour**: the full lists |
| Add / edit expense | Date, project, house (optional, multiple-house projects only), category, supplier, amount, paid now or on account, payment method, note, optional receipt photo. Warns before saving a likely duplicate. Quick-add form on phone |
| Schedule | Weekly calendar with a row per worker and a column per day. Assign a worker to a project, copy last week, and confirm each day as full day, half day or absent |
| Workers | Each worker's day rate and balance owed. A worker's page lists days worked, pay earned and payments made; record a payment |
| Suppliers | Each supplier's balance owed. A supplier's page lists purchases on account and payments made; record a payment |
| Reports | Profit by project; expenses by category, project or date range; labour by worker or project; payments in and out; CSV export; every report prints to PDF |
| Quotes | List of quotes. A new quote is built by ticking categories, typing quantities and prices, and saving. Opening a saved quote shows it as it prints, with Download PDF beside it |
| Settings | Business name, expense categories, password, active sessions, backup status and "Download full backup". Quote settings: company details, logo, usual comments, and the categories quotes are built from, each with its items and its own comments |

### Quotes

A quote is built from templates, added up automatically, and produced as a PDF in the business's existing layout. It is not sent from the app: the owner views it on screen or downloads the PDF and passes it on however they like.

- **Two layouts**, chosen on each quote. *Project quote* is the pavilion and deck format: a project total at the top, then a table with its own subtotal for each category. *Single table* is the fence format: a "For" block with the customer's name and address, then every item in one table headed "Your cost", then the total. In the single table a one-amount category such as Permit is a row of its own, and when several categories are used each starts with its name.
- **HST is a choice on each quote**, a tick box, on either layout. Ticked, the quote shows the subtotal, the HST worked out in dollars, and a total that includes it; the single table labels the line "Sales tax" with the rate beside it, as the existing fence quotes do. Not ticked, the total carries the note "* Excludes HST". The rate is set in Settings (13% to start with), and a quote keeps the rate it was saved with.
- **Customer name** is optional. When filled in it prints with the address.
- **Finding a quote.** Every quote is given a number no other quote has, and saving a second quote under a number already used is refused. The list of quotes can be searched by number, address, city or customer name.
- **Shared fences.** A fence shared with a neighbour is quoted by typing the customer's share as the unit price; the column is headed "Your cost". There is no separate quote for the neighbour.
- **Viewing.** Opening a saved quote shows its PDF page by page, as pictures made on the server. This works in every browser, including phones and browsers with no PDF viewer of their own, which would otherwise offer the file as a download. Download PDF gives the file itself.
- **Starting empty.** A new quote's address, city and customer name start empty; nothing is carried over from an earlier quote. Only the number is filled in, with the next free one.

- **Categories.** A quote is made of categories such as Deck & Roof, Pavilion, Fence and Optional items. On a new quote the owner ticks the ones that apply. Each has one name, used both in the project total and as the heading of its table.
- **Items.** Ticking a category fills in its usual item descriptions. The owner types a quantity and a unit price on the rows that apply. A row with no quantity is left off the quote. A row can be reworded for one quote, and extra rows can be added.
- **One-amount categories.** A category such as Permit holds a single figure with no items. It shows as its own line in the project total.
- **Calculation.** Nothing on a quote is added up by hand. Each row's total is quantity times unit price, each table has a subtotal, the project total is the sum of the selected categories, and HST, when ticked, is worked out on that total. The page works these out as the owner types; the server works them out again when the quote is saved, and the PDF uses the server's figures.
- **Comments.** There is one list of usual comments, and any category can be given a list of its own (Fence starts with the ones from the existing fence quotes). The comments box on a quote is filled in from what is ticked: the ticked categories' own comments, or the usual comments when none of them has any. When several ticked categories have their own, the lists are joined in the order of the categories, a comment they share appears once, and the numbering starts again from 1. The box changes as categories are ticked until the owner types in it; after that it is left as typed, with a button to fill it in again. Comments print on the last page.
- **PDF.** Letter size. Page one has the black header with the company name (and logo, if one is uploaded, beside it), the date, quote number and address, the project total, one table per category and the contact footer. Tables that do not fit continue on further pages. A row priced at $0.00 prints in red, as on the existing quotes.
- **Font.** The existing quotes are set in Century Gothic, a commercial font that cannot be copied into the app. Where the machine has it, it is used. On the server the PDF uses TeX Gyre Adventor, a free font of the same design installed with apt (`fonts-texgyre`). The few labels that were in Arial use the PDF's built-in Helvetica.
- **Templates.** Company name, the line under it, contact details, closing words, the note beside the total, the next quote number, the logo, the usual comments, and the categories with their items and their own comments are all edited under Settings. A saved quote keeps its own copy of every name and description, so changing or deleting a template never alters a quote already written.
- **Numbering.** A new quote is filled in with the next free number: one more than the highest number used so far, or 1001 for the very first. If a next number is set in Settings, numbering continues from that instead. The number can be overtyped, but two quotes cannot share one.

### How projects are organised

1. Home shows two cards: **Fences** and **Other projects**.
2. Under Fences, a new project is either a **single house** or **multiple houses**.
   - Single house: the house number or address is the project name.
   - Multiple houses: you enter the subdivision name and then the house numbers.
3. Under Other projects, a new project just takes a name, such as "Miller deck".
4. Every project can also hold the customer's name and phone, the agreed price, and start and finish dates. A multiple-house project has no price of its own: each house has its own customer and its own agreed price, and the project's total is the sum of its houses.

### House by house

For a multiple-house project the Finance tab is a table with one row per house, in house-number order. Each row shows the house's customer, agreed price, amount received and amount pending, followed by the fields for a new payment (amount, date, how it was paid, note) and an Add button. One row is saved at a time, after the usual confirmation.

- Opening a row shows that house's payments, each with its note and the total received so far, and lets you set the house's customer and agreed price.
- The same price can be put on every house at once; a house that differs is then changed in its own row.
- A payment for such a project always belongs to one house, whether it is entered in the table or from Home.
- A payment cannot be moved from one house to another. One entered on the wrong house is voided there, with a reason, and entered again on the right house, so both houses keep a true record.
- A second table gives cost and profit per house. An expense tagged to a house is that house's own cost. Everything else on the project, meaning untagged expenses and all labour, is split equally between the houses, exact to the cent. Profit per house is therefore an estimate; the total for all houses is exact.
- A payment that was saved against the whole project before this existed is listed separately until you choose the house it came from.

In a multiple-house project an expense counts for all the houses together, which suits one lumber delivery for a whole street. You can pick one house when a cost belongs to it alone. In a single-house project every expense is for that house.

Costs that belong to no project, such as fuel, tools and insurance, go under General expenses. They are not spread across projects.

A finished project is marked done: it leaves the pickers and the Home cards but stays in reports, and can be reopened.

### Labour schedule and pay

- **Plan.** On the weekly calendar you assign each worker to a project for a day or a run of days. "Copy last week" repeats the previous plan.
- **Confirm.** On or after the day, you confirm each planned day as worked or absent. A worked day is a full day unless you change it to a half day. Past days that are still unconfirmed are highlighted on Home so none are forgotten.
- **Pay owed.** Each worker has a day rate. A full day earns the day rate and a half day earns half of it. The rate is stored on the day when it is confirmed, so changing a worker's rate later never alters past days.
- **Split days.** A worker can do a half day on one project and a half day on another.
- **Changes.** A confirmed day can be corrected afterwards; the change is recorded in the audit log.
- **Labour cost.** A project's labour cost is the pay for the days confirmed on it. A day with no project counts as general labour.

Workers do not log in. Days are recorded by the owner.

### Payments and balances

Three running balances show who is owed money at any moment.

| Who | Amount owed is | Goes down when |
| --- | --- | --- |
| Worker | Pay for confirmed days | You record a payment to the worker |
| Supplier | Purchases marked "on account" | You record a payment to the supplier |
| Customer | The project's agreed price | You record a payment from the customer |

- A payment records the date, amount, method (cash, e-transfer, cheque, card) and a note.
- Client payments are entered on the project's Finance tab, or from Home by choosing the project. Each payment shows the total received up to that point.
- A saved payment can be changed, whether it came from a client or went to a worker or a supplier. Changing its note needs nothing more. Changing its amount, date or method needs a reason, and that reason is shown under the payment from then on, with the old and new figures and the time of the change. Every change is kept; none can be edited or removed.
- Before anything that sets or changes an amount is saved, the app asks "are you sure?" and shows the figure about to be saved. This covers adding, changing and voiding payments and expenses, the agreed price, a worker's day rate, and confirming a work day (which sets pay). The dialog opens with Cancel selected, so a stray click or Enter saves nothing.
- Paying a worker more than is owed leaves a negative balance, which is carried against later work. That covers an advance without a separate feature.
- Supplier payments reduce the supplier's overall balance and are not matched to individual purchases. A supplier's page can be filtered by date to check against their monthly statement.
- Materials returned to a supplier are entered as an expense with a negative amount, marked as a return. It lowers the project's cost and, if the purchase was on account, the supplier's balance.
- In a multiple-house project each house has its own customer balance: that house's agreed price minus what its customer has paid. Every other project has one balance.
- Changing a saved expense's amount needs a reason, which is shown under the expense from then on with the old and new amount. Its other details can be changed without one.
- When the agreed price changes because of extra work, you edit the price on the project; the change is recorded in the audit log.

Nothing is ever hard-deleted. An expense or payment entered by mistake is voided with a reason and stays in the database, so past totals can always be explained.

The duplicate warning appears when a new expense has the same date, amount and supplier as an existing one. Each form also carries a one-time token, so a submit that is retried on a weak phone connection saves once.

## Data model

All money is stored as whole cents in integer columns, never as floating point, so totals are always exact to the cent. Amounts are entered as the total paid, tax included.

| Table | Key columns | Notes |
| --- | --- | --- |
| projects | id, section (fence/other), fence\_type (single/multiple), name, customer\_name, customer\_phone, price\_cents, status (active/done), started\_on, finished\_on, note | fence\_type is set only in the fence section. price\_cents is the agreed price of a single-house or other project; it is empty for a multiple-house project, whose price is the sum of its houses |
| houses | id, project\_id, house\_number, customer\_name, customer\_phone, price\_cents, note | Only for multiple-house fence projects. Each house has its own customer and agreed price |
| expenses | id, date, project\_id, house\_id, category\_id, supplier\_id, description, amount\_cents, pay\_status (paid/on\_account), method, note, receipt\_id, voided\_at, void\_reason, created\_at, updated\_at | No project means a general expense. On account requires a supplier. A negative amount is a return. Index on date, project\_id and supplier\_id |
| categories | id, name, archived | Seeded with lumber, hardware, concrete, stain and paint, equipment rental, permits, disposal, fuel, tools, vehicle, insurance, other |
| suppliers | id, name, phone, note, archived | |
| supplier\_payments | id, supplier\_id, date, amount\_cents, method, note, voided\_at, void\_reason | |
| customer\_payments | id, project\_id, house\_id, date, amount\_cents, method, note, voided\_at, void\_reason | house\_id says which house paid, in a multiple-house project; empty for every other project |
| expense\_edits | id, expense\_id, at, old\_amount\_cents, new\_amount\_cents, note | One row per change to an expense's amount; note is the reason. Rows are only ever added |
| customer\_payment\_edits, worker\_payment\_edits, supplier\_payment\_edits | id, payment\_id, at, old\_amount\_cents, new\_amount\_cents, old\_date, new\_date, old\_method, new\_method, note | Three tables of the same shape, one per kind of payment. One row per change to a payment's amount, date or method; note is the reason. Rows are only ever added |
| workers | id, name, phone, day\_rate\_cents, active | |
| work\_days | id, worker\_id, project\_id, date, status (planned/worked/absent), half\_days (1 or 2), rate\_cents, pay\_cents, note | rate\_cents and pay\_cents are stored when the day is confirmed. No project means general labour |
| worker\_payments | id, worker\_id, date, amount\_cents, method, note, voided\_at, void\_reason | |
| receipts | id, sha256, mime, size, stored\_path, uploaded\_at | Files on disk under /var/lib/ridge/receipts; JPEG, PNG, HEIC and PDF only |
| audit\_log | id, at, action, entity, entity\_id, before\_json, after\_json, device, ip | Append-only record of every change |
| settings | key, value | Business name, session timeouts, and what prints on a quote: company name, contact details, closing words, usual comments, next quote number |
| quote\_categories | id, name, kind (items/amount), position, comments | The parts of a job that can be ticked on a quote. comments is the category's own list, empty when it uses the usual comments |
| quote\_template\_items | id, category\_id, description, position | The usual item descriptions of a category |
| quotes | id, number, date, customer\_name, address, city, layout (sections/simple), tax\_rate\_bp, comments, created\_at, updated\_at | number is unique. tax\_rate\_bp is the HST rate added to this quote (1300 = 13%), empty when it excludes HST. The logo is a file in the data folder, not in the database |
| quote\_sections | id, quote\_id, position, name, kind, amount\_cents | A quote's own copy of each category it uses; amount\_cents only for a one-amount section |
| quote\_lines | id, section\_id, position, description, qty\_hundredths, unit\_price\_cents | Quantity is stored in hundredths, so 12.5 is exact. Row total = quantity × unit price, rounded half up to the cent |
| user | id, username, password\_hash, failed\_logins, locked\_until | Exactly one row |
| sessions | id\_hash, created\_at, last\_seen, expires\_at, device, ip, user\_agent | Server-side sessions, revocable |

### How the totals are calculated

Balances and project totals are always calculated from the entries, never stored, so they cannot drift out of step. Voided entries are left out of every total.

| Figure | Calculation |
| --- | --- |
| Day's pay | rate\_cents × half\_days ÷ 2, rounded to the cent |
| Worker balance | Pay for worked days − payments to the worker |
| Supplier balance | Expenses on account − payments to the supplier |
| Customer balance | Agreed price − payments from the customer |
| Multiple-house project price | Sum of its houses' agreed prices |
| House pending | House's agreed price − payments from that house |
| House cost | Expenses tagged to the house + an equal share of the project's untagged expenses and labour |
| House profit so far | House's agreed price − house cost |
| Project cost | Project's expenses + pay for days worked on it |
| Profit so far | Agreed price − project cost |

A worker's planned and worked days on one date cannot add up to more than one full day.

The database uses SQLite's foreign keys, CHECK constraints and STRICT tables, so invalid data (a missing project, an on-account expense with no supplier, a day that is neither half nor full) is refused by the database itself, not only by the app. Triggers enforce the rest: no deletes from expenses, payments or work days that have been confirmed, and no changes to the audit log or to the history of payment changes.

Two build notes follow from that. STRICT tables reject SQLAlchemy's default column types (VARCHAR, DATE, BOOLEAN), so the models use custom types that map to TEXT and INTEGER. Schema changes are numbered steps of plain SQL in `app/migrations.py`, run in order when the app starts; the step a database has reached is stored in the database file. A step that rebuilds a table would drop its triggers, so triggers are created again after every upgrade, and a test checks that they exist. Alembic was dropped: its SQLite mode works by rebuilding tables, which fits badly with STRICT tables and triggers.

## Security

The site is on a public subdomain, but only your three devices can open it. The data includes workers' names and pay and customers' names, so security rests on three layers: a hardened server that exposes only HTTPS, a certificate check that turns away every other device before it reaches the app, and a password.

### Device certificates

A network address such as a MAC address cannot be used for this: it never leaves your local network, so the server never sees it. A client certificate does the same job and cannot be copied by someone who merely knows it exists.

- A private certificate authority is created once on your laptop by `deploy\device-cert.ps1`, locked with a passphrase. Its private key never goes on the server; it lives in the laptop's `secrets` folder and your password manager.
- Each of the three devices gets its own certificate, valid for two years, as a file with a one-time import password. It is installed in the Windows certificate store, as an iOS profile, or as an Android user certificate. Each device needs a screen lock. The script refuses a fourth certificate until one is revoked.
- Caddy requires a certificate on every connection and applies two checks, both of which must pass: the certificate was issued by that authority, and it is one of the certificates on the allowed list. A lost device is cut off by revoking it on the laptop and sending the new list (`push.ps1 devices`), which reloads Caddy. A replacement device gets a new certificate.
- Caddy passes the certificate's name to the app, so sessions and the audit log record which device was used.
- Browser support varies on phones, so installing and testing the certificate on all three devices is part of the first build stage.
- The subdomain appears in public certificate logs as soon as its HTTPS certificate is issued, so strangers can learn the name. They still cannot open a connection.

### Login and sessions

- One owner login. Password hashed with Argon2id; minimum 14 characters. The device certificate is the second factor, so there is no 2FA code.
- After 5 failed attempts the login locks for 15 minutes, doubling on each further failure up to 4 hours. Only a device with a certificate can reach the login page, so a stranger cannot trigger the lock.
- Sessions: random 256-bit id in a cookie marked Secure, HttpOnly, SameSite=Strict, with the `__Host-` prefix. Only a hash of the id is stored. Idle timeout 12 hours, absolute limit 14 days; both are settings. A "log out everywhere" button revokes all sessions.
- Every form carries a CSRF token; every state change is a POST.
- Re-entering the password is required to change the password or download a full backup.
- A forgotten password is reset from the laptop with `deploy\push.ps1 password`, or with `ridge set-password` on the server through the DigitalOcean console.

### Web layer

- Caddy serves HTTPS only (TLS 1.2+, HSTS) and redirects port 80.
- Headers: a strict Content-Security-Policy (scripts only from the app itself), X-Frame-Options DENY, X-Content-Type-Options nosniff, Referrer-Policy no-referrer, Permissions-Policy blocking camera and location. The pages have no inline scripts or styles and load nothing from another site, so the policy needs no exceptions.
- No rate limiter at the proxy: a device without a certificate never reaches the app, and stock Caddy has none built in.
- Uvicorn listens on a Unix socket that only Caddy can open. The app takes the client address and device name only from the headers Caddy sets.
- No public sign-up page, no API docs page (FastAPI's /docs is disabled in production), and a generic 404 for anything unknown.
- Uploaded receipts are identified by their file signature, not by the type the browser declares. Images are re-encoded to JPEG and scaled down on the server, which removes location data and keeps files small. Uploads are capped at 15 MB. Files are renamed to their hash and served only to a logged-in session with a download header, never executed.

### Server

- DigitalOcean Cloud Firewall plus ufw: inbound 443 and 80 open, SSH (22) open only to your home IP, or closed entirely and reached through the DigitalOcean web console. Fail2ban guards SSH.
- SSH by key only; root login and passwords disabled.
- unattended-upgrades installs security patches daily, including Caddy from its own repository, and reboots at 4:00 AM when a patch needs it.
- The app runs as its own unprivileged user under systemd with NoNewPrivileges, ProtectSystem=strict and PrivateTmp; it can write only to /var/lib/ridge.
- The app also has no network access of its own (it only answers Caddy over the socket), so it cannot send data anywhere even if it were made to misbehave.
- The backup job runs as a separate user that can read the data and holds the Spaces key. The app user cannot read that key.
- The Spaces key lives in a file only the backup user can read, never in the code. The server holds no session signing key (sessions are random ids looked up in the database). A copy of every secret is kept in your password manager, so a rebuild never depends on the old server.
- The SQLite file and uploads folder are readable only by the app user and the backup user.
- Your DigitalOcean account can take over the server and your GitHub account holds the code, so both use 2FA, and the repository is private. Code reaches the server only from your laptop, over SSH with your key.

### Monitoring

An outside uptime checker has no certificate and cannot load a page, so the check runs the other way. Every 5 minutes a systemd timer loads the app's health page locally and then pings Healthchecks.io; if the pings stop, you get an email. Healthchecks.io also confirms each nightly backup. Settings lists active sessions with device name and last-seen time. There is no login alert email and no email service: a new device needs a new certificate, which only you can issue.

## Reliability and backups

If the server is lost, at most 24 hours of entries are lost with it, and the system can be rebuilt on a fresh droplet from a backup. The target for a rebuild is under 30 minutes; the yearly drill below measures the real figure.

### Nightly backup (3:30 AM Toronto time)

1. `sqlite3 .backup` makes a consistent copy of the live database without stopping the app, then `PRAGMA integrity_check` verifies it.
2. The copy and the uploads folder are packed into one archive and encrypted with age. Every archive is complete on its own, so deleting old ones never loses a file. The key pair is made on the server during setup; `push.ps1` then moves the private key to your laptop and removes it from the server, which keeps only the public key. A compromised server therefore cannot read the backups.
3. rclone uploads the archive to a private DigitalOcean Spaces bucket in a different region from the droplet, about $5 a month for 250 GB. It uses a key limited to that one bucket, and the job confirms the archive arrived whole. Only the encrypted archive leaves Canada.
4. Retention: 14 days. After tonight's archive is confirmed, the job deletes archives older than that.
5. The job leaves a note in the data folder that Settings reads to show when the last backup was made, and pings Healthchecks.io on success, so a missed or failed backup emails you.

Two limits of this setup are worth knowing. A problem that goes unnoticed for more than 14 days cannot be undone from Spaces. And an attacker who took over the server could delete the copies in Spaces, because the upload key can also delete. The downloaded copies below cover both.

If the receipts folder ever grows past a few gigabytes, switch to uploading each receipt once instead of every night.

### Download full backup

- Settings has a "Download full backup" button. It asks for your password again.
- It builds a fresh snapshot at that moment, not last night's: the database, every uploaded file, and CSV files of all projects, expenses, work days and payments that open in Excel without the app.
- The file is an AES-256 encrypted zip. It opens with 7-Zip using the backup password you set in Settings (setting or changing it asks for the login password); Windows' built-in zip viewer cannot open it. A backup always opens with the password that was set when it was made.
- Nothing is left on the server afterwards. The audit log records each download, and Settings shows the date of the last one and reminds you after 30 days.
- Keep one copy on the laptop and one on a pendrive stored somewhere else. These are the long-term archive and the only copies a compromised server cannot reach.

### Restore test

Once a quarter, open a downloaded backup with 7-Zip and check the spreadsheets against the live site. Once a year, rebuild the whole system on a throwaway droplet with `push.ps1 setup` and `ridge restore`, using only a backup and your password manager; `ridge restore` checks the database and prints how many projects and expenses it holds before putting it in place. A backup that has never been restored is not a backup.

### Keeping data correct

- SQLite runs in WAL mode with `synchronous=FULL`, so a crash or power loss never leaves a half-written entry. Writes start with `BEGIN IMMEDIATE` and a busy timeout, so two requests never fail on a lock.
- Each save (entry plus audit record) happens in one transaction: it fully succeeds or nothing changes.
- Schema changes are numbered upgrade steps. Before running any, the app copies the database aside (for example `ridge.db.before-step-2`), and the deploy script takes its own backup as well.
- Python dependencies are pinned with hashes, so a rebuild installs exactly the same versions.

## Deployment and running costs

The system costs about $11 a month (USD, before tax) and needs roughly 15 minutes of upkeep a month.

| Item | Monthly cost (USD) |
| --- | --- |
| Droplet, 1 GB RAM, Toronto (TOR1) region | $6 |
| DigitalOcean Spaces for backups | $5 |
| Domain | Already owned |
| TLS certificate, Healthchecks.io | $0 on free tiers |
| Total | about $11 |

### Setting up the server

1. Create the droplet in TOR1 with your SSH key, so the live data stays in Canada.
2. Point a subdomain such as `books.yourdomain.ca` at the droplet's IP with an A record.
3. Fill in `deploy\settings.conf`: the address, the droplet's IP, the backup bucket and its key.
4. On your laptop, run `deploy\device-cert.ps1 new "Name"` three times to create the certificate authority and the three device certificates.
5. Run `deploy\push.ps1 setup`. It uploads the app, the settings and the list of allowed devices, then runs one `setup.sh` on the server that configures ufw, fail2ban and key-only SSH, turns on automatic security updates, installs Caddy with the allowed certificates, installs Python and the app, creates the app and backup users and the systemd service, and installs the backup and heartbeat timers. It can be run again at any time.
6. Run `deploy\push.ps1 user` to set your password, install a certificate on each device, and set the backup password in Settings.
7. Save the `secrets` folder (certificate authority and backup key), its passphrase and `deploy\settings.conf` in your password manager.

[DEPLOY.md](DEPLOY.md) has every step in full.

### Deploying updates

`deploy\push.ps1 deploy` runs the tests on the laptop, uploads the app and runs `release.sh` on the server. That builds the new version beside the running one, installing the pinned, hash-checked packages into a fresh virtual environment, and starts it once against a copy of the data, so a version that cannot start or whose table upgrade fails is discarded before it touches anything. Then the site stops for a few seconds, the database is copied aside, and the new version starts. If it does not answer, the previous version and that copy are put back together, so old code never runs against a new schema.

The code is kept in a GitHub repository, which is the record of every version and a copy that does not depend on the laptop. Deploys do not pass through it: the app goes straight from the laptop to the server over SSH, so the server holds no GitHub credentials. Commit and push before each deploy, so GitHub always holds exactly what is running. Nothing secret is in the repository: the settings file, the device certificates, the backup key and the data are all excluded. Running the tests and `pip-audit` on GitHub at every change is still to be added.

### Routine upkeep

- Monthly: download a full backup to the laptop and pendrive; glance at `deploy\push.ps1 status`.
- When a dependency has a security fix: update `requirements.txt`, run the tests, rebuild the lock, deploy.
- Quarterly: run the restore test and apply other dependency updates.
- Yearly: run the rebuild drill; rotate the backup encryption key; check when the device certificates expire.

## Code layout and build plan

The app is roughly 4,500 lines of Python and templates, buildable in five stages of about a week each, with every stage usable on its own. Both figures are estimates.

```
ridge/
  app/
    main.py            entry point for the server
    application.py     builds the app: security headers, error pages, routes
    config.py          settings from the environment file
    db.py              SQLite engine, pragmas, triggers
    models.py          SQLAlchemy tables, STRICT-safe column types
    money.py           cents and day-pay helpers
    auth.py            login, sessions, CSRF, device name from Caddy
    web.py             templates, redirects, form helpers
    cli.py             init-user, set-password, seed-demo, clear-entries
    routes/            home, projects, expenses, schedule, workers,
                       suppliers, quotes, reports, settings
    services/          balances, project totals, schedule, CSV exports,
                       backup download, quotes, audit log
    templates/         Jinja2 pages
    static/            app.css, app.js, favicon.svg (all written for this app)
  (app/migrations.py)  numbered upgrade steps for databases that hold data
  tests/               pytest: day pay, balances, project totals,
                       schedule rules, login, quotes, backup
  deploy/
    device-cert.ps1    laptop: the device authority and the device certificates
    push.ps1           laptop: upload, then run setup, a deploy or a device update
    make-lock.py       laptop: rebuild the hash-pinned package list
    settings.example.conf
    server/            what runs on the droplet: setup.sh, release.sh, devices.sh,
                       backup.sh, restore.sh, heartbeat.sh, the 'ridge' command,
                       Caddyfile, the systemd units and requirements.lock
  DEPLOY.md            the step-by-step deployment guide
```

| Stage | Delivers |
| --- | --- |
| 1. Foundation | Server setup, Caddy with certificates working on all three devices, password login, nightly backup and heartbeat running from day one |
| 2. Projects and expenses | The two sections, single and multiple-house fence projects, categories, suppliers, add/edit/void expenses, duplicate warning, download full backup |
| 3. Labour | Workers and day rates, weekly schedule, confirming full day, half day or absent, worker payments and balances |
| 4. Payments and reports | Customer payments, supplier accounts, project profit, the Home screen, reports, CSV export, print styles |
| 5. Polish | Receipt photos, audit log screen, phone quick-add, restore test and rebuild drill |

Tests cover day pay, the three balances and project totals with exact expected cents, the schedule rules, and the login flow including lockout, since those are where mistakes would cost the most.

### Build status

The app in this folder runs locally and covers stages 2 to 4: login, both project sections, expenses, the labour schedule, workers, suppliers, customer payments, reports and CSV export. See [README.md](README.md) for how to run it.

The full backup download and everything on the server side of stage 1 are built as well: the device certificates, the server setup, deploys with roll-back, the nightly backup, restore and the heartbeat, all in `deploy/`. The setup, a deploy, the nightly backup to Spaces and a restore from it have been run on the real droplet (December 2026), and from outside only SSH and the web ports answer. The certificates were shown on the laptop to admit allowed devices and refuse all others on a real TLS connection; the same test in a browser against the droplet waits for the address to exist in DNS.

Not built yet: receipt photos, the audit log screen (changes are recorded but there is no page to read them), the chart on Home, and automatic tests on every change (CI).