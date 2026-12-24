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

The app answers three questions: what has each project cost, who is working where, and who is owed money. It also writes quotes and invoices. It is not a tax or payroll system: it adds HST to a quote or an invoice but keeps no HST accounts, and it does no payroll deductions, no stock control and no bank import. Keep giving receipts and statements to your accountant as you do now.

| Screen | What it does |
| --- | --- |
| Home | Two cards, Fences and Other projects. Client payments across all projects: total received so far, total agreed, total still owed, and one bar per project showing received against agreed. Below that: cash in hand and the Digital balance, what is owed to workers and suppliers, today's crew and the latest expenses |
| Banking | Two cards, Cash and Digital, each with its balance and this month's money in and out, and a line for what is owed on the credit card. Each opens a page with the balance, a chart of money in and out by month, where the money went, every transaction with the balance after it, and forms to add a deposit, a withdrawal or a move by hand. Described below |
| Add client payment | Reached from Home: choose the project, then the amount, date, how it was paid and a note |
| Project list | The projects in one section, active first, each with a bar of received against agreed; start a new project |
| Project | Four tabs. **Overview**: the six totals, houses, spending by category, labour by worker. **Finance**: received against the agreed price, a form to add a client payment with a note, every payment with its note and the running total, and how the project stands. For a multiple-house project the Finance tab is instead a table with one row per house, described below. **Expenses** and **Labour**: the full lists |
| Add / edit expense | Date (today or earlier), project, house (optional, multiple-house projects only), category, supplier, amount, paid now or on account, how it was paid (required when paid now), note, optional receipt photo. Warns before saving a likely duplicate. Quick-add form on phone |
| Schedule | Weekly calendar with a row per worker and a column per day. Assign a worker to a project, copy last week, and confirm each day as full day, half day or absent |
| Workers | Each worker's day rate and balance owed. A worker's page has a month calendar showing which days were scheduled, which were worked and are waiting for payment, and which have been paid; under it, record a payment and tick the days it is for, then the lists of payments and days |
| Suppliers | Each supplier's balance owed. A supplier's page lists purchases on account and payments made; record a payment |
| Reports | Profit by project; expenses by category, project or date range; labour by worker or project; payments in and out; CSV export; every report prints to PDF |
| Quotes | List of quotes. A new quote is built by ticking categories, typing quantities and prices, and saving. Opening a saved quote shows it as it prints, with Download PDF beside it |
| Invoices | List of invoices, showing which are marked paid and what the unpaid ones add up to. A new invoice is written on the same form as a quote, or filled in from a quote with Make an invoice. Opening a saved invoice shows it as it prints, with Download PDF, the Paid mark and Delete |
| Settings | Business name, the day Banking counts from and what the credit card owed that day, expense categories, password, active sessions, backup status and "Download full backup". Quote and invoice settings: company details, logo, usual comments, the categories quotes and invoices are built from, each with its items and its own comments, and the invoice details (HST/GST number, next invoice number, usual note) |

### Quotes

A quote is built from templates, added up automatically, and produced as a PDF in the business's existing layout. It is not sent from the app: the owner views it on screen or downloads the PDF and passes it on however they like.

- **Two layouts**, chosen on each quote. *Project quote* is the pavilion and deck format: a project total at the top, then a table with its own subtotal for each category. *Single table* is the fence format: a "For" block with the customer's name and address, then every item in one table headed "Your cost", then the total. In the single table a one-amount category such as Permit is a row of its own, and when several categories are used each starts with its name.
- **HST is a choice on each quote**, a tick box, on either layout. Ticked, the quote shows the subtotal, the HST worked out in dollars, and a total that includes it; the single table labels the line "Sales tax" with the rate beside it, as the existing fence quotes do. Not ticked, the total carries the note "* Excludes HST". The rate is set in Settings (13% to start with), and a quote keeps the rate it was saved with.
- **Customer name** is optional. When filled in it prints in bold with the address.
- **Bold figures.** The subtotal, the tax and the total, labels and amounts alike, print in bold on both layouts.
- **Finding a quote.** Every quote is given a number no other quote has, and saving a second quote under a number already used is refused. The list of quotes can be searched by number, address, city or customer name.
- **Shared fences.** A fence shared with a neighbour is quoted by typing the customer's share as the unit price; the column is headed "Your cost". There is no separate quote for the neighbour.
- **Viewing.** Opening a saved quote shows its PDF page by page, as pictures made on the server. This works in every browser, including phones and browsers with no PDF viewer of their own, which would otherwise offer the file as a download. Download PDF gives the file itself.
- **Starting empty.** A new quote's address, city and customer name start empty; nothing is carried over from an earlier quote. Only the number is filled in, with the next free one.
- **Address suggestions.** As the address is typed, the addresses and job names already in the system are offered under the box: those on earlier quotes and invoices (found by address or by customer name) and the names of projects. Choosing one fills in its city, and the customer's name if that box is still empty. The City box offers the cities already used. All of this comes from the system's own database. Nothing is sent to, or loaded from, a map or address service, so no address leaves the system and the page policy needs no exception. Suggestions from an outside service (Google needs an account and a payment card; free ones exist) were considered and left out for that reason.

- **Categories.** A quote is made of categories such as Deck & Roof, Pavilion, Fence and Optional items. On a new quote the owner ticks the ones that apply. Each has one name, used both in the project total and as the heading of its table.
- **Items.** Ticking a category fills in its usual item descriptions. The owner types a quantity and a unit price on the rows that apply. A row with no quantity is left off the quote. A row can be reworded for one quote, and extra rows can be added.
- **One-amount categories.** A category such as Permit holds a single figure with no items. It shows as its own line in the project total.
- **Calculation.** Nothing on a quote is added up by hand. Each row's total is quantity times unit price, each table has a subtotal, the project total is the sum of the selected categories, and HST, when ticked, is worked out on that total. The page works these out as the owner types; the server works them out again when the quote is saved, and the PDF uses the server's figures.
- **Comments.** There is one list of usual comments, and any category can be given a list of its own (Fence starts with the ones from the existing fence quotes). The comments box on a quote is filled in from what is ticked: the ticked categories' own comments, or the usual comments when none of them has any. When several ticked categories have their own, the lists are joined in the order of the categories, a comment they share appears once, and the numbering starts again from 1. The box changes as categories are ticked until the owner types in it; after that it is left as typed, with a button to fill it in again. Comments print on the last page.
- **PDF.** Letter size. Page one has the black header with the company name (and logo, if one is uploaded, beside it), the date, quote number and address, the project total, one table per category and the contact footer. Tables that do not fit continue on further pages. A row priced at $0.00 prints in red, as on the existing quotes.
- **Font.** The existing quotes are set in Century Gothic, a commercial font that cannot be copied into the app. Where the machine has it, it is used. On the server the PDF uses TeX Gyre Adventor, a free font of the same design installed with apt (`fonts-texgyre`). The few labels that were in Arial use the PDF's built-in Helvetica.
- **Templates.** Company name, the line under it, contact details, closing words, the note beside the total, the next quote number, the logo, the usual comments, and the categories with their items and their own comments are all edited under Settings. A saved quote keeps its own copy of every name and description, so changing or deleting a template never alters a quote already written.
- **Numbering.** A new quote is filled in with the next free number: one more than the highest number used so far, or 1001 for the very first. If a next number is set in Settings, numbering continues from that instead. The number can be overtyped, but two quotes cannot share one.

### Invoices

An invoice is written, added up, viewed and downloaded exactly as a quote is: the same form, the same categories and items, the same two layouts, the same address suggestions and the same PDF code. It follows the business's own invoice, which is the fence quote's single-table layout with these differences.

- **Heading.** It is headed "INVOICE #" with its number, then the date, then the business's HST/GST number in bold.
- **The total sits between two heavy lines**: one under the sales tax and one under the total, of the same weight.
- **No comments page.** A quote's comments (how long it is valid, the deposit) do not belong on an invoice.
- **A note under the total**, in small italic type, in the place where the business's sample invoice carried a line saying payment had been received. That line is not used. The note is optional and is for things like how to pay or when payment is due. An invoice with no note prints nothing there.
- **HST is ticked to start with**, because an invoice from a registered business charges it. It can be unticked. Without HST the invoice shows the total alone: no tax line, and no "Excludes HST" note, which on a quote means tax is still to come.
- **The single-table layout is chosen to start with**, as on the sample. The project layout is there for a job that was quoted that way.

**What is set once in Settings**, and used on every invoice until changed there: the HST/GST number, the number the next invoice is offered, and the usual note a new invoice starts with. The company name, contact details, logo, closing words and HST rate are the ones quotes use. The HST/GST number starts empty and the line is left off until it is filled in; the invoice form and the invoice's own page say so while it is missing. It is a detail of the business, not of one invoice, so an invoice printed again later carries the number then in Settings.

**Made from a quote.** A quote's page has Make an invoice. It opens a new invoice filled in with the quote's customer, address, layout and every row, with today's date and an invoice number. Nothing is saved until it is saved there, everything can be changed first, and the quote is not altered. The invoice remembers which quote it came from.

**Numbers.** Invoices have a series of their own, so a quote and an invoice may share a number and two invoices may not. Each new invoice is offered the next number, which the owner sets once in Settings to continue from the invoices already issued. It then moves up by itself every time an invoice is saved. A number is therefore never given to a second invoice, even after the first is deleted: an invoice that reached a client keeps its number to itself.

**An invoice is a document and nothing more.** Saving, changing or deleting one changes no balance anywhere. What a client has paid is recorded on the project's Finance tab, and only there, so there is one answer to "what does this client owe" and not two that can disagree.

**Paid and Unpaid** are marks the owner puts on an invoice, on its page, with the day it was paid. The list shows the mark on every invoice, how many are not marked paid and what they add up to, and can show only the paid or only the unpaid ones. The mark is the owner's own note: it records no payment and moves no total, and both the alert and the message after it say that the money itself goes on the project's Finance tab. It can be taken off again. It is not printed: the PDF is the same either way.

**Deleting an invoice** needs a reason, unlike deleting a quote, because an invoice may already be with a client. The History line keeps its number, who it was for, its total, whether it was marked paid and why it went. The database refuses to remove an invoice the history does not record. To correct an invoice, Edit is the right step; Delete is for one written by mistake.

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

### A worker's calendar: scheduled, worked and paid days

Each worker's page opens with a month calendar. Every date is one of four things, by colour, with a legend under it:

| Colour | Meaning | Where it comes from |
| --- | --- | --- |
| Blue | Scheduled | A day planned on the Schedule and not yet confirmed |
| Amber | Payment pending | A day confirmed as worked that has not been paid in full |
| Green | Paid | A worked day a payment has been ticked against, in full |
| Grey | Absent | A day marked absent |

A date shows "Full" or "Half". The arrows move a month at a time. Tapping a date lists what was on it: the project, full or half day, the pay, whether it is paid, and which payment paid it. A line under the calendar gives the month's days worked, pay earned, how much of it is paid and how much is pending. These are the only colours in the app besides black, white, grey and red; none is told by colour alone, because the legend, each date's link and the lists below say it in words.

Nothing is marked on the calendar itself. The owner does three things by hand, as before, and the colours follow: plans days and confirms them on the Schedule, and records payments on the worker's page.

**How a day becomes paid.** When the owner records a payment to a worker, the form lists that worker's worked days still waiting for payment, each with what it still needs. The owner ticks the days the payment is for. The page adds up what is ticked and fills in the amount, which can be overtyped. The days ticked can be changed later on the payment's Change page, without a reason, since no money changes.

**One rule keeps this safe: a day is paid only because money from a recorded payment has been put against it.** There is no separate "paid" tick that could say Paid while the balance says owed. What a worker has earned, has been paid and is owed is worked out exactly as before, from the days and the payments. Ticking days only says which days the money is for, so it cannot change a balance. The two always agree:

> balance owed = pay of worked days not yet covered − money paid that is not against any day

| Case | What happens |
| --- | --- |
| The payment equals the days ticked | Those days are paid |
| The payment is more than the days ticked | The days are paid; the rest is "not against any day" (the worker is paid ahead by it, or it is used later) |
| The payment is less than the days ticked | Days are filled oldest first. Money paid earlier and not against a day (an advance) is used as well. If it still falls short, the last day is part paid and stays pending, showing how much of it is paid |
| A payment with no days ticked | Recorded as before. Nothing is marked paid, and the page says so |
| A payment is voided or deleted | Its days go back to payment pending. The alert says which days first |
| A payment's amount is reduced | It comes off its latest days first |
| A paid day is put back to planned, marked absent or deleted | It lets go of the money. The money stays recorded as paid to the worker, not against a day. The alert says so first |
| A paid full day is cut to a half day | It keeps what a half day pays; the rest is not against a day |

**Payments made before this existed** have no days ticked, so their days show as pending although the balance is right. The worker's page says how much paid money is not against any day and offers one button, "Put it against the oldest unpaid days", which fills the oldest waiting days first. It adds and changes no payment. The owner can instead open a payment and tick its days.

Hours are not recorded: pay is by full or half day at the day rate.

### Payments and balances

Three running balances show who is owed money at any moment.

| Who | Amount owed is | Goes down when |
| --- | --- | --- |
| Worker | Pay for confirmed days | You record a payment to the worker |
| Supplier | Purchases marked "on account" | You record a payment to the supplier |
| Customer | The project's agreed price | You record a payment from the customer |

- A payment records the date, the amount, how it was paid and a note. The date is today or earlier: Banking counts an entry from the moment it is saved, so one dated ahead would be in today's balance before the money had moved, and a year typed wrong would do the same. An expense follows the same rule. How it was paid must be chosen: it decides where the money is counted in Banking (below). A payment from a client can be cash, e-transfer, cheque, direct deposit, the client's card or another digital way. A payment to a supplier, and an expense paid at once, can be cash, e-transfer, cheque, direct deposit, debit card, credit card or another digital way. A payment to a worker has the same choices without the cards.
- Client payments are entered on the project's Finance tab, or from Home by choosing the project. Each payment shows the total received up to that point.
- A saved payment can be changed, whether it came from a client or went to a worker or a supplier. Changing its note needs nothing more. Changing its amount, date or method needs a reason, and that reason is shown under the payment from then on, with the old and new figures and the time of the change. Every change is kept; none can be edited or removed.
- Before anything that sets or changes an amount is saved, the app asks "are you sure?" and shows the figure about to be saved. This covers adding, changing and voiding payments and expenses, the agreed price, a worker's day rate, and confirming a work day (which sets pay). The dialog opens with Cancel selected, so a stray click or Enter saves nothing.
- Paying a worker more than is owed leaves a negative balance, which is carried against later work. That covers an advance without a separate feature.
- A payment to a worker can be ticked against the days it is for, which is what shows a day as paid on the worker's calendar (see above). This never changes the balance.
- Supplier payments reduce the supplier's overall balance and are not matched to individual purchases. A supplier's page can be filtered by date to check against their monthly statement.
- Materials returned to a supplier are entered as an expense with a negative amount, marked as a return. It lowers the project's cost and, if the purchase was on account, the supplier's balance.
- In a multiple-house project each house has its own customer balance: that house's agreed price minus what its customer has paid. Every other project has one balance.
- Changing a saved expense's amount, its date, how it was paid, or paid now against on account needs a reason, which is shown under the expense from then on with what it was and what it became. Each of these decides which balance the expense counts in, so it follows the rule a payment has. Its other details (project, category, supplier, description, note) can be changed without one.
- An amount is typed with a point for the cents. A comma counts only where it separates thousands, as in 1,250.00. An amount typed as 12,50 is refused with that explanation: read the other way it would be saved as $1,250.00. The alert before saving shows the same thing.
- A payment the app refuses (an amount it cannot read, a date after today) comes back on the same page with what was typed and ticked still in the form and the reason beside it. Nothing is saved until it is put right.
- When the agreed price changes because of extra work, you edit the price on the project; the change is recorded in the audit log.

### Banking: Cash, Digital and the credit card

Banking shows where the business's money stands, split by how it moved. It has its own item in the menu and opens on two cards.

| Side | What counts on it |
| --- | --- |
| **Cash** | Everything paid or received in cash. Its balance is the cash in hand |
| **Digital** | Everything paid or received any other way: e-transfer, cheque, direct deposit, debit card, a client's card, other digital |
| **Credit card** (a line under the two cards) | What has been bought on the business's credit card and not yet paid off |

**The rule that keeps it exact: Banking keeps no copy of any payment.** A payment from a client, a payment to a worker or a supplier, and an expense paid at once are each entered once, where they always were. Banking reads them every time it is opened and adds them up. So when one is changed, voided or deleted, it is changed or gone in Banking too. There is nothing to keep in step and nothing that can disagree with the rest of the system. The tests check every balance against a second calculation made a different way.

| Entry | Effect |
| --- | --- |
| Payment from a client | In |
| Payment to a worker or a supplier | Out |
| Expense paid at once | Out. A return, entered as a negative expense, is In |
| Expense on a supplier's account | Nothing. The money moves when the supplier is paid |
| Deposit or withdrawal made by hand | In or Out |
| Money moved between Cash and Digital | Out of one, into the other, as one entry |
| Anything voided | Not counted |

"How it was paid" decides the side, which is why it must be chosen on every payment and every expense paid at once.

**The credit card is kept apart on purpose.** Something bought on a credit card takes nothing from the bank that day; the money leaves when the card's bill is paid. Counting the purchase and the bill would count the same money twice. So a credit card purchase raises what is owed on the card, and recording the bill being paid (from Digital, or from Cash) is what takes the money out and lowers what is owed. A debit card comes straight out of the bank, so it counts as Digital.

**Where the balances start.** Cash and Digital start at zero on a start date and count every entry dated from that day on. The date is set to the day Banking is first switched on and can be changed under Settings. Entries dated earlier stay exactly as they are in their projects and reports; they do not move these balances, and the message after saving one says so. Moving the date earlier counts older entries as well; nothing is deleted either way.

**The credit card starts from what it owed that day.** Its first bills pay for purchases made before the start date. Counted from zero, those bills would leave the card below zero by that amount for good. So Settings has one amount beside the start date, "Owed on the credit card that day", taken from the card's statement and left at 0.00 if the card was clear. The card's total starts from it. It is listed as the first line on the card's page, "Owed on the card at the start", and is not counted as something charged.

**Changes to those two are kept.** Every balance follows from the start date and that amount, so each change to either is recorded with what it was and what it became, and the last ten are listed under the form in Settings.

**Running totals, not a bank statement.** The balances are totals of what has been entered in this system. Cash in hand equals the cash really held as long as every cash movement is entered, including cash the owner puts in or takes out. Digital is not expected to equal the bank statement, and nothing compares it with one.

**Below zero.** A cash payment for more than the cash in hand is saved, because it really happened; refusing it would leave a real payment to a worker unrecorded. The message after saving says cash in hand is now below zero, and the Cash page, the Banking page and Home show it in red until the missing cash is entered. The message is added whenever a save takes cash in hand lower and leaves it below zero, whatever was saved: a cash payment, or a client's cash payment being reduced, voided or deleted. It is not repeated after a save that left cash where it was. Digital below zero is shown plainly, without alarm: it started from zero, not from what was in the bank.

**Entries made by hand** are for money that is none of the entries above:

| Entry | Example |
| --- | --- |
| Deposit | The owner puts money in; a loan received |
| Withdrawal | The owner takes money out; a bank fee; a tax payment; a loan payment |
| Move | Cash taken to the bank, cash drawn from it, or the credit card bill paid. One entry does both sides, so the two can never be entered unevenly |

A manual entry is dated on a day that has come and that Banking counts. It follows the rules of every other money entry: the alert before saving, a reason for changing its amount, date or how it went (kept under it), Void, and Delete with a reason and a line in the history. How a move went (e-transfer, cheque and so on) is optional, and can be taken off again. The form says that a purchase or a payment to a worker belongs where it always was, because entering it here as well would count it twice.

**Each side's page** leads with the balance. Under it:

- **In and out by month**, for up to the last twelve months: money in as a column above a line and money out as a column below it, on one scale. It uses two tones, grey and black, so it reads the same in print and to anyone who cannot tell colours apart; which is which is also said by position and by the legend. Pointing at a month, or reaching it with the keyboard, shows its figures, and the same figures are in a table under the chart.
- **The period.** One row of choices (this month, last month, last three months, this year, everything, or two dates) with direction, words to find and, on Digital, how it was paid. Everything under that row is for the period chosen. Last three months is this month and the two before it. A period that begins before the start date is named, added up and downloaded from the start date, because nothing earlier is counted; one that ends before it says so. On the credit card's page the sentence gives what was charged, what was paid off and what was refunded: a return of something bought on the card lowers what is owed, but it is not a payment.
- **Where it went**: one bar for each kind of spending, largest first, with its amount: each expense category, Workers, Suppliers, and each kind of withdrawal. Beyond seven kinds the smallest are added together. An expense category that happens to be named like one of Banking's own kinds ("Workers", "Bank fee") is kept apart from it and says what it is. A payment to a supplier settles a running account, not one purchase, so it shows as Suppliers and not under a category. The Digital page also lists money in and out by how it was paid.
- **Transactions**, newest first: the date, what it was, who or what it was for, in or out, and the balance after it. Entries of one day are in the order they were saved. A line that comes from a payment or an expense links to where it was entered; a line made by hand can be changed, voided or deleted there. The list downloads as a spreadsheet.

**Entries dated after today.** A date after today is refused, so there are none unless one was saved before that became the rule. Such an entry keeps its date and still counts. Each Banking page it counts on says how many there are and how much, with a link that lists them, and the line itself is marked "After today". It can still be changed, and its date put right.

**Entries made by hand before the start date.** When the start date is moved later, deposits, withdrawals and moves made by hand before it stop counting, like every other entry dated earlier. A payment or an expense is still on its own page; an entry made by hand has no other page. So each side's page lists them under "Made by hand before the start date", where they can still be changed, voided or deleted, and the message after saving the start date says how many there are. They count again if the start date is moved back.

**Entries that cannot be placed.** A payment saved before "how it was paid" was required, or an expense marked "Card" before debit and credit cards were told apart, is counted on neither side if it is dated since the start date. The Banking page lists these under "Needs sorting", each with a link to say how it was paid. An old entry may otherwise keep what it has: nothing is forced onto it.

Not covered: money given back to a client. It can only be entered as a withdrawal by hand, and the project still shows the full amount received.

### Voiding and deleting

An entry made by mistake can be dealt with in two ways.

- **Void** keeps it on screen, crossed out, with the reason, and leaves it out of every total. It is for an expense or payment that should stay visible as a mistake.
- **Delete** removes it for good from every list and every total. What stays is one line on the History page saying what it was (date, amount, who, which project, how it was paid), when it was deleted, from which device and why. A voided entry can be deleted too.

A single entry is deleted on its own, deliberately:

| What | How |
| --- | --- |
| An expense, a payment (from a client, to a worker, to a supplier), a deposit, withdrawal or move made by hand in Banking, a confirmed work day | Delete beside the entry, with a reason. The alert says what it changes, for example "What Sam Ortiz is owed goes down by $240.00" |
| An invoice | Delete on the invoice's page, with a reason. It changes no balance, but it may already be with a client |
| A planned or absent work day, a quote, a quote category or item | The alert only |
| An expense category | Only while no expense uses it; otherwise it is archived |

**Deleting a project, house, worker or supplier never removes or changes money that involves someone else.** A day a worker was confirmed as having worked is pay he is owed whatever happens to the project. A purchase on a supplier's account is still owed to the supplier. Money a client paid was really received. None of that may disappear as a side effect of deleting the thing it was filed under. So each such entry is either kept and re-filed where it still counts, or it stops the delete until it has been dealt with on its own.

| Deleting | Money entries under it | What goes with it |
| --- | --- | --- |
| A project | Payments from clients stop the delete: mark the job Done instead, or delete the payments first, each with a reason. Its expenses and confirmed work days are kept and moved to General, so what workers and suppliers are owed does not change; each expense's description then says which project it was under | Houses, days that were only planned or absent, payments already voided |
| A house | Nothing stops it. Its payments are kept and wait under "Payments not yet given to a house" to be given to the right one; its expenses stay with the project under All houses | Only the house |
| A worker | Confirmed work days or payments stop the delete: untick Active instead, which keeps everything | Days that were only planned or absent, payments already voided |
| A supplier | Expenses bought from it or payments to it stop the delete: tick Archived instead, or edit an expense to move it to the right supplier | Expenses and payments already voided |

Before any of these, a page shows exactly what would be kept, what would be deleted, or why it cannot be deleted and what to do instead. The name must be typed to confirm, on top of the usual alert. For a job that is finished or cancelled the right step is Done, not Delete: Delete is for something entered by mistake.

The login, the settings and the history itself cannot be deleted. The history can be added to and never changed: the database refuses an update or delete on it. It also refuses to delete an expense, a payment, a confirmed work day or an invoice unless the history already holds a line about it, written after that entry was created, so nothing with money in it can disappear without a trace, even through a fault in the app.

**A number is never given out twice.** Every entry has a number, which is how a Void, Delete or Change button finds it. Left to itself the database gives the number of the newest entry to the next one once that entry is deleted, so a page still open on another device or tab would then be pointing at a different entry from the one it shows. The app therefore numbers entries itself: one more than the highest number that kind of entry has ever had, counting the deleted ones, which the history remembers. A button for an entry that has been deleted answers "Not found".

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
| expense\_edits | id, expense\_id, at, old\_amount\_cents, new\_amount\_cents, note, old\_date, new\_date, old\_method, new\_method, old\_pay\_status, new\_pay\_status | One row per change to an expense's amount, date, way of paying or paid now / on account; note is the reason. The last six are empty on a row saved before they were kept. Rows are only ever added |
| customer\_payment\_edits, worker\_payment\_edits, supplier\_payment\_edits | id, payment\_id, at, old\_amount\_cents, new\_amount\_cents, old\_date, new\_date, old\_method, new\_method, note | Three tables of the same shape, one per kind of payment. One row per change to a payment's amount, date or method; note is the reason. Rows are only ever added |
| workers | id, name, phone, day\_rate\_cents, active | |
| work\_days | id, worker\_id, project\_id, date, status (planned/worked/absent), half\_days (1 or 2), rate\_cents, pay\_cents, note | rate\_cents and pay\_cents are stored when the day is confirmed. No project means general labour |
| worker\_payments | id, worker\_id, date, amount\_cents, method, note, voided\_at, void\_reason | |
| bank\_entries | id, date, kind (in/out/move), account (cash/digital), to\_account (cash/digital/card, for a move), amount\_cents, reason, method, note, voided\_at, void\_reason | Money put in, taken out or moved by hand in Banking. The only money entries that exist for Banking alone: every balance there is otherwise worked out from the payments and expenses above, and none is stored. bank\_entry\_edits keeps the changes made to one, like the other payment-edit tables |
| worker\_payment\_days | id, payment\_id, work\_day\_id, amount\_cents | Money from one payment put against one worked day: what makes a day "paid" on the calendar. One row per payment and day; a day can be covered by more than one payment. It counts in no total, and goes with its payment or its day when either is deleted |
| receipts | id, sha256, mime, size, stored\_path, uploaded\_at | Files on disk under /var/lib/ridge/receipts; JPEG, PNG, HEIC and PDF only |
| audit\_log | id, at, action, entity, entity\_id, before\_json, after\_json, device, ip, summary, reason, part\_of | Append-only record of every change. For a delete, summary says in words what the entry was, reason why it went, and part\_of what it was deleted along with; the History page reads these. A change to the Banking start date or to what the card owed that day is filed under entity banking\_settings with the old and new values. Index on entity and entity\_id, which is how the highest number an entry ever had is looked up |
| settings | key, value | Business name, session timeouts, the day Banking counts from (banking\_start) and what the credit card owed that day in cents (banking\_card\_opening), what prints on a quote (company name, contact details, closing words, usual comments, next quote number) and what only an invoice has (invoice\_hst\_number, invoice\_next\_number, invoice\_note) |
| quote\_categories | id, name, kind (items/amount), position, comments | The parts of a job that can be ticked on a quote. comments is the category's own list, empty when it uses the usual comments |
| quote\_template\_items | id, category\_id, description, position | The usual item descriptions of a category |
| quotes | id, number, date, customer\_name, address, city, layout (sections/simple), tax\_rate\_bp, comments, created\_at, updated\_at | number is unique. tax\_rate\_bp is the HST rate added to this quote (1300 = 13%), empty when it excludes HST. The logo is a file in the data folder, not in the database |
| quote\_sections | id, quote\_id, position, name, kind, amount\_cents | A quote's own copy of each category it uses; amount\_cents only for a one-amount section |
| quote\_lines | id, section\_id, position, description, qty\_hundredths, unit\_price\_cents | Quantity is stored in hundredths, so 12.5 is exact. Row total = quantity × unit price, rounded half up to the cent |
| invoices | id, number, date, customer\_name, address, city, layout, tax\_rate\_bp, note, quote\_number, paid\_on, created\_at, updated\_at | number is unique among invoices. note prints under the total. quote\_number is the quote it was made from, if any. paid\_on is the Paid mark, empty while unpaid; it is a note and counts in no total |
| invoice\_sections, invoice\_lines | as quote\_sections and quote\_lines | An invoice's own copy of its categories and rows, so changing a quote or a template never alters an invoice |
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

The database uses SQLite's foreign keys, CHECK constraints and STRICT tables, so invalid data (a missing project, an on-account expense with no supplier, a day that is neither half nor full) is refused by the database itself, not only by the app. Triggers enforce the rest: no delete of an expense, a payment, a confirmed work day or an invoice that the history does not record, no changes to the audit log or to the history of payment changes, and two rules a CHECK alone lets through when a value is empty (a move must name the account the money went to; a fence project is single or multiple). The triggers are put in each time the app starts, and one whose wording has changed in a newer version replaces the old one.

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
- It builds a fresh snapshot at that moment, not last night's: the database, every uploaded file, and CSV files of all projects, expenses, work days, payments and entries made by hand in Banking, which open in Excel without the app.
- The file is an AES-256 encrypted zip. It opens with 7-Zip using the backup password you set in Settings (setting or changing it asks for the login password); Windows' built-in zip viewer cannot open it. A backup always opens with the password that was set when it was made.
- Nothing is left on the server afterwards. The audit log records each download, and Settings shows the date of the last one and reminds you after 30 days.
- Keep one copy on the laptop and one on a pendrive stored somewhere else. These are the long-term archive and the only copies a compromised server cannot reach.

### Restore test

Once a quarter, open a downloaded backup with 7-Zip and check the spreadsheets against the live site. Once a year, rebuild the whole system on a throwaway droplet with `push.ps1 setup` and `ridge restore`, using only a backup and your password manager; `ridge restore` checks the database and prints how many projects and expenses it holds before putting it in place. A backup that has never been restored is not a backup.

### Keeping data correct

- SQLite runs in WAL mode with `synchronous=FULL`, so a crash or power loss never leaves a half-written entry. Writes start with `BEGIN IMMEDIATE` and a busy timeout, so two requests never fail on a lock.
- Each save (entry plus audit record) happens in one transaction: it fully succeeds or nothing changes.
- Schema changes are numbered upgrade steps. Before running any, the app copies the database aside (for example `ridge.db.before-step-2`), and the deploy script takes its own backup as well. If a file of that name is already there and holds a different database (an older backup that was put back and is now upgraded in its turn), the new copy is kept beside it with the time added to its name, so the copy is always of the database that was upgraded.
- Step 7 widened the list of ways a payment can be marked as paid, which the database itself enforces on the four money tables. SQLite has no command to change such a rule, and rebuilding four tables of money entries to change one line would be more risk than the change deserves. The step uses the procedure SQLite documents for this case: the rule's text is replaced where the database keeps it, inside the upgrade's transaction. No row is read or written. Before changing anything it stops at a table whose rule is worded in a way it does not know. Afterwards it confirms that every table that had the old rule has the new one and that SQLite's integrity check, which re-tests every row against the rules, passes; a failure leaves the database exactly as it was. It was tried on copies of two existing databases before release: every row and total was unchanged.
- Step 8 only adds: six columns that keep the old and new date and way of paying of a changed expense, and an index on the history.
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
    methods.py         the ways of paying, and which side of Banking each belongs to
    routes/            home, banking, projects, expenses, schedule, workers,
                       suppliers, quotes, invoices, reports, settings
    services/          balances, project totals, banking, schedule, CSV exports,
                       backup download, quotes, invoices, audit log
    templates/         Jinja2 pages
    static/            app.css, app.js, favicon.svg (all written for this app)
  (app/migrations.py)  numbered upgrade steps for databases that hold data
  tests/               pytest: day pay, balances, project totals, banking,
                       schedule rules, login, quotes, invoices, backup,
                       numbering and the database's own rules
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

The full backup download and everything on the server side of stage 1 are built as well: the device certificates, the server setup, deploys with roll-back, the nightly backup, restore and the heartbeat, all in `deploy/`. The setup, a deploy, the nightly backup to Spaces and a restore from it have been run on the real droplet (December 2026), and from outside only SSH and the web ports answer. The address has its HTTPS certificate, a Windows laptop and a Mac have each opened the site with their device certificates, and a request without one is refused. A phone has not been tried yet.

Not built yet: receipt photos, the audit log screen (changes are recorded but there is no page to read them), the chart on Home, and automatic tests on every change (CI).