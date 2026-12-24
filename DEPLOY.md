# Deploying Ridge Finance

How to put the system on a DigitalOcean droplet so that only three devices can open it,
and how to look after it afterwards. Everything is done from this laptop with two scripts:

| Script | What it is for |
| --- | --- |
| `deploy\device-cert.ps1` | Makes the certificate each allowed device needs |
| `deploy\push.ps1` | Sends things to the server and runs them there |

**Where this stands.** Everything in this guide has been run on the real droplet
(December 2026): the setup, the firewall, a deploy, the nightly backup to Spaces, a
restore from it, and the HTTPS certificate for the address. A Windows laptop and a Mac
have each opened the site with their device certificates, and a request without one is
refused. Checked from outside, only SSH and the web ports are open and plain http only
redirects. Not yet tried: an iPhone or an Android phone.

## What you end up with

- The site at your own address, over HTTPS, with a certificate that renews itself.
- A connection is accepted only from a device holding one of your three device
  certificates. Everyone else is refused before they see a login page.
- On top of that, the password login.
- A backup every night at 3:30 AM to DigitalOcean Spaces, encrypted before it leaves the
  server, kept for 14 days. And a "Download full backup" button in Settings.
- Security updates that install themselves.

Cost: about $6 a month for the droplet and $5 for Spaces.

## Before you start

You need Git for Windows on this laptop (it supplies OpenSSL) and the SSH client that
comes with Windows.

**1. An SSH key**, if you do not have one. It is how the laptop proves itself to the server.

```powershell
ssh-keygen -t ed25519
```

Press Enter at each question. Then show the public half, to paste into DigitalOcean:

```powershell
Get-Content $env:USERPROFILE\.ssh\id_ed25519.pub
```

**2. The droplet.** In DigitalOcean choose: Ubuntu 24.04 LTS, the Basic $6 plan
(1 GB memory), the Toronto region, and "SSH Key" as the way to log in, pasting the key
from step 1. Note the droplet's IP address.

**3. The address.** At your domain provider add an A record for the subdomain you want,
such as `books`, pointing at the droplet's IP address. It can take a few minutes to
spread.

**4. The backup bucket** (can be added later). In DigitalOcean create a Spaces bucket,
private, in a region other than the droplet's (for example NYC3). Then create a Spaces
access key limited to that bucket, with read, write and delete. Note the bucket name, the
region, the key and the secret.

**5. Alerts** (optional). At Healthchecks.io create two checks: one expecting a ping
every 5 minutes, one expecting a ping every day. Note each check's ping address.

## Step 1: the settings

Copy `deploy\settings.example.conf` to `deploy\settings.conf` and fill it in: your
address, the droplet's IP, and the bucket details if you have them. The file explains
each line. It holds secrets and is ignored by git.

## Step 2: the three device certificates

```powershell
.\deploy\device-cert.ps1 new "Office laptop"
```

The first time, it creates the device authority and asks you to choose a passphrase for
it. You are asked for that passphrase every time you make a certificate, so keep it in
your password manager. Repeat with a name for each of the other two devices:

```powershell
.\deploy\device-cert.ps1 new "Owner phone"
```

Each run prints the file to install on that device (a `.p12` file in `secrets\devices`)
and a one-time import password. A fourth device is refused until one is revoked.

If Windows will not run the script, start it this way instead:

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\device-cert.ps1 new "Office laptop"
```

## Step 3: set the server up

```powershell
.\deploy\push.ps1 setup
```

It runs the tests, uploads the app, your settings and the list of allowed devices, then
sets the server up. Allow about five minutes the first time. It ends by listing what is
open, whether a test backup worked, and what to do next.

If you set up backups, it also brings a file called `secrets\backup-private-key.txt` to
this laptop and removes it from the server. **That key is the only thing that can open
the nightly backups.** Put it in your password manager the same day.

## Step 4: create the login

```powershell
.\deploy\push.ps1 user
```

It asks for a password of at least 14 characters. The username is `owner`.

## Step 5: install a certificate on each device

Get the device's `.p12` file onto it (a USB cable or your own cloud drive), and type the
import password by hand rather than sending it along with the file.

**Windows.** Double-click the file. Choose "Current User", enter the import password,
leave the rest as offered, and finish. Close and reopen Edge or Chrome. Firefox keeps its
own list: Settings, Privacy & Security, Certificates, View Certificates, Your
Certificates, Import.

**iPhone or iPad.** Open the file from the Files app. Then go to Settings, where
"Profile Downloaded" appears near the top; tap it, tap Install, and enter the phone's
passcode and then the import password. Use Safari: other browsers on an iPhone cannot use
the certificate.

**Android.** Settings, then search for "certificate". Choose "Install a certificate" (or
"Install from storage"), then "VPN & app user certificate", pick the file and enter the
import password. The phone must have a screen lock. Use Chrome.

**Mac.** Double-click the file, add it to the "login" keychain and enter the import
password. The first time Safari or Chrome uses it, allow access.

Then open your address on the device. The browser asks which certificate to use: choose
"Ridge - " followed by the device's name. The login page appears.

Once all three devices can log in, delete the `.p12` files and their password files from
`secrets\devices`. Each device now holds its own copy and nothing else needs one.

## Step 6: check it, and store the keys

1. Open the address in a browser that has no certificate, such as a private window on a
   friend's phone. It must fail to connect, with no login page.
2. In the app go to Settings, Backups. Set a backup password, then press "Download full
   backup" and check the zip opens in 7-Zip with that password.
3. See how the server is doing:

```powershell
.\deploy\push.ps1 status
```

4. Put these in your password manager. With them, the whole system can be rebuilt on a
   new server; without them it cannot.

| Keep | Where it is | What it is for |
| --- | --- | --- |
| The `secrets\ca` folder and its passphrase | this laptop | Making device certificates |
| `secrets\backup-private-key.txt` | this laptop | Opening the nightly backups |
| The backup password | you chose it in Settings | Opening a downloaded backup |
| The login password | you chose it in step 4 | Logging in |
| `deploy\settings.conf` | this laptop | The server's settings and the bucket key |

## Day to day

**A new version of the app.** Commit and push to GitHub first, so GitHub always holds
exactly what is running. Then:

```powershell
.\deploy\push.ps1 deploy
```

The app goes from this laptop to the server; the server never connects to GitHub. The
site is down for a few seconds. The new version is first started on a copy of the
data; if it cannot start, nothing changes. If it starts but then does not answer, the
previous version and its data are put back.

**A changed setting.** Edit `deploy\settings.conf`, then run `.\deploy\push.ps1 setup`
again.

**A lost or stolen device.** Do all three, in this order:

```powershell
.\deploy\device-cert.ps1 revoke "Owner phone"
```

```powershell
.\deploy\push.ps1 devices
```

Then, in the app: Settings, "Log out everywhere", and change the password. The lost
device is shut out as soon as the second command finishes.

**A replacement device.** After revoking the old one:

```powershell
.\deploy\device-cert.ps1 new "Owner phone"
```

```powershell
.\deploy\push.ps1 devices
```

**Certificates run out after two years.** This shows when:

```powershell
.\deploy\device-cert.ps1 list
```

Replace one the same way as a lost device: revoke it, make a new one, send the list.

**A forgotten login password.**

```powershell
.\deploy\push.ps1 password
```

**A terminal on the server.**

```powershell
.\deploy\push.ps1 ssh
```

There, the `ridge` command does the common things: `ridge status`, `ridge logs`,
`ridge devices`, `ridge backup-now`.

## Handing the system over to the owner

Do these in order, once testing is finished.

**1. Clear what was entered while testing.**

```powershell
.\deploy\push.ps1 clear-entries
```

It lists what is about to go and asks you to type `CLEAR`. Projects, expenses, the
schedule, workers, suppliers, payments, quotes, invoices, the record of changes, the test
login and the backup password are cleared. The set-up is kept: the business name, expense
categories, everything under Settings > Quotes and invoices (the HST/GST number and the
usual invoice note included), and the logo. The old database is moved into a folder on
the server beside the new one, not deleted, and the command names it.

The next quote number and the next invoice number are part of the set-up, so they stay
where testing left them. Before the first real invoice, the owner puts the number their
real series continues from under Settings > Quotes and invoices > Invoice details.

The day Banking counts from is part of the set-up too, and so is the amount beside it,
what the credit card owed that day. With the test entries cleared, Cash and Digital are
both at zero whatever that day is. Under Settings > Banking, the owner sets the day to the
first day of real use and the amount to what the card's statement shows as owed on that
day (0.00 if the card is clear, or if an amount typed while testing is still there).

**2. Create the owner's login.**

```powershell
.\deploy\push.ps1 user
```

Give the owner this password as a starting one. They change it themselves under
Settings > Password the first time they log in.

**3. Swap your test device for the owner's three.**

```powershell
.\deploy\device-cert.ps1 revoke "Developer laptop"
```

Then `new` once for each of the owner's devices, and send the list:

```powershell
.\deploy\push.ps1 devices
```

Install each certificate on its device (step 5 above), check each one opens the site,
then delete the `.p12` files and their password files.

**4. The owner sets the backup password** under Settings > Backups and downloads a first
backup, so that only they know it.

**5. Give the owner, for their password manager:** the address; the `secrets` folder and
the passphrase of the device authority; `secrets\backup-private-key.txt`; and
`deploy\settings.conf`. Keep your own copies if you will go on issuing certificates and
sending updates.

**6. The owner's DigitalOcean account:** two-factor sign-in on, and your access through
a team invitation of your own rather than the owner's sign-in.

The copies of the test data left on the server can be deleted once the owner is happy.
From a terminal on the server (`.\deploy\push.ps1 ssh`):

```
rm -rf /var/lib/ridge/before-*
```

The test backups in the bucket hold only test data and delete themselves after 14 days.

## Restoring from a backup

Restoring replaces the live data. What was there is not deleted: it is moved to a folder
beside it, which the command names when it finishes.

**From a downloaded backup.** Open the zip with 7-Zip and take out `ridge.db`. Copy it to
the server and restore it (use your droplet's address in place of SERVER):

```powershell
scp .\ridge.db root@SERVER:/root/ridge.db
```

```powershell
.\deploy\push.ps1 ssh
```

Then, on the server:

```
ridge restore /root/ridge.db
```

**From last night's backup.** The server cannot open its own backups, so lend it the key
for a moment:

```powershell
scp .\secrets\backup-private-key.txt root@SERVER:/root/key.txt
```

Then, on the server:

```
ridge restore latest /root/key.txt
shred -u /root/key.txt
```

**Onto a new droplet.** Create the droplet, put its IP in `deploy\settings.conf`, point
the A record at it, run `.\deploy\push.ps1 setup`, then restore as above. The same device
certificates keep working, because the new server is given the same list.

## Starting with the data you entered while testing

The server starts empty. To begin with what is in your local copy instead, restore that
copy's database the same way as a downloaded backup: the file is `data\ridge.db`. It
brings its own login with it, so set a proper password straight afterwards with
`.\deploy\push.ps1 password`.

## What the setup does on the server

| Area | What is done |
| --- | --- |
| Packages | Python, SQLite, Caddy (from Caddy's own repository), ufw, fail2ban, age, rclone, the quote font. All installed with apt: no Docker, nothing loaded from a CDN |
| Firewall | Everything closed except web traffic (80, 443) and SSH (22). SSH can be limited to one address with `SSH_FROM` |
| SSH | Keys only; password logins switched off |
| Updates | Security updates install daily; the server restarts itself at 4 AM when one needs it |
| The app | Runs as its own unprivileged user, restarts itself if it stops, can write only to its data folder, and has no network access of its own |
| Caddy | HTTPS for your address; requires a device certificate that is both issued by your device authority and on the allowed list |
| Backup | Every night at 3:30 AM: copy the database, check the copy, encrypt, upload, confirm it arrived, delete copies older than 14 days |
| Heartbeat | Every 5 minutes, if set up: tells Healthchecks.io the app is answering |

| On the server | What is there |
| --- | --- |
| `/var/lib/ridge` | The data: `ridge.db`, uploaded files, database copies made before each deploy |
| `/opt/ridge/current` | The running version of the app (the last three are kept) |
| `/etc/ridge` | The server's settings and the backup bucket's key |
| `/etc/caddy/ridge-devices` | The device authority's certificate and the allowed devices |

## If something goes wrong

**The browser shows a certificate or connection error instead of the login page.** That
browser is not offering an allowed certificate. Check the certificate is installed on the
device, that you are using the browser named in step 5, and that the list was sent with
`.\deploy\push.ps1 devices`. Close every window of the browser and try again: browsers
remember a refusal until restarted.

**The setup stops with a message starting "STOPPED".** The message says what to correct.
Nothing is half-done in a way that matters: correct it and run the setup again.

**The address does not work at all, even from an allowed device.** The A record may not
have spread yet, or it points somewhere else. Caddy fetches the HTTPS certificate only
once the address reaches the droplet. If you use DigitalOcean's cloud firewall as well,
it must allow ports 80 and 443.

**To see what the app or Caddy said.** Open a terminal on the server with
`.\deploy\push.ps1 ssh`, then `ridge logs` for the app or `journalctl -u caddy -n 50`
for Caddy.

**You are locked out of SSH** (for example `SSH_FROM` names an address you no longer
have). Use the droplet's Console in the DigitalOcean control panel, which does not go
through SSH, and run `ufw allow 22/tcp`.
