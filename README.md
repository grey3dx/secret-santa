# Secret Santa Gmail relay

A small, persistent, **manual-pair** email relay. The historical draw sheet and Google Forms are **not yet connected**. The old `ss.py` draw script remains for reference, but its SendGrid sender has been disabled; use this relay's commands instead of `ss.py` to send mail.

For each registered pair, two festive emails (HTML with a plain-text fallback) start separate conversations:

- The Santa gets **Your Secret Santa assignment**, based on the repository’s existing `mailtemplate.html`: their giftee’s name and, when supplied, mailing address, phone, and gift/delivery notes. Reply to that message to reach the giftee. The relay does not add the giftee’s contact email to the Santa’s message, but organizer-provided notes may contain identifying details.
- The recipient gets **Message your Secret Santa**. Reply to that message to reach their Santa; no mailing details are included.

The relay sends through Gmail SMTP, polls the same dedicated Gmail account through IMAP, checks the sender and reply-chain headers, and creates a fresh message in the *other person's* conversation. It extracts the incoming plain-text MIME part, escapes it for a festive HTML template, and sends both HTML and plain-text alternatives. It does not try to guess which text is visible in HTML-only replies; those are left unforwarded for operator inspection. The relay does not forward original mail headers, attachments, or remote images. New messages merely addressed to a relay alias are not accepted. SMTP reply headers and matching subjects encourage two Gmail conversations, but no SMTP-based app can guarantee how Gmail or another mail client visually groups threads.

## Verification levels

Run the full offline suite with Python 3.12 and `openssl` installed:

```sh
python3 -m unittest discover -s tests -v
```

`tests/test_email_proxy.py` and `tests/test_test_mode.py` exercise the proxy with simulated transport components. `tests/test_integration_local.py` additionally uses actual `smtplib` over a loopback TLS SMTP socket, actual `imaplib` over a loopback IMAP socket, and a persistent SQLite database. It covers test draw → invitations → reply relay → restart/deduplication, a pre-DATA recipient refusal followed by recovery, and an accepted send interrupted before the database update followed by Sent-folder reconciliation. It generates an ephemeral self-signed certificate, binds only to `127.0.0.1`, uses invented `example.test` addresses, and never contacts Gmail or sends mail to the Internet. CI runs full test discovery (including the legacy-mail guard) and a separate focused protocol-integration check.

**These tests cannot establish that Gmail accepts the account credentials, classifies incoming authentication as expected, stores messages in Sent as expected, threads both conversations in real inboxes, or that the Raspberry Pi image runs on your host.** The opt-in real-world check is the controlled test-mode procedure below with a separate Gmail account and inboxes you own. After explicitly sending test invitations, inspect both inbox conversations, reply on each side, confirm the other participant receives the relay without the sender's address, restart the worker, and inspect `outbox-status` and the Gmail Sent folder for duplicates. No automated test initiates this live check.

## Setup on a Raspberry Pi or other Docker host

1. Create a **dedicated personal `@gmail.com` account**. Enable 2-Step Verification and create an app password for this app. Google recommends OAuth where practical; app passwords may be unavailable for some account configurations. Do not use your primary personal mailbox.
2. Install Docker Engine and the Compose plugin on the Pi. Clone the repo. Copy `.env.proxy.example` to `.env.proxy`; edit it with the dedicated address and app password. Keep `.env.proxy` private (`chmod 600 .env.proxy`); **do not commit or paste the password**. This file is ignored by Git and omitted from the Docker build context.
3. Run `docker compose build` and `docker compose up -d`. The worker needs outbound access to `imap.gmail.com:993` and `smtp.gmail.com:465`; no incoming ports are published. Compose uses a persistent named volume for SQLite and restarts the worker unless stopped.
4. Confirm worker status with `docker compose ps` and `docker compose logs proxy`. It will not send invitations until explicitly requested.

Python 3.12 can run the same commands without Docker (the proxy uses only the standard library). Set `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` and optionally `PROXY_DB` in your shell; use `python3 email_proxy.py ...` in place of the Compose commands below. Do not put passwords on the command line.

## File-driven test mode

Use **three or more inboxes you control**. The test draw is separate from production: it reads only `test-input.txt`, uses the existing shuffle from `generator.py` (without historical-pair exclusions), rejects duplicates and self/reciprocal assignments, and creates a fresh test SQLite database. It sends **nothing** until you explicitly run `test-send`. Names in the test invitation are derived from the mailbox local part, since the input file contains only addresses; profile/address fields are left blank. The list, test database, credentials, and previews must stay private. Never use actual participants for this trial.

1. Copy `test-input.example.txt` to `test-input.txt` and put one test mailbox per line. Blank lines and lines starting with `#` are ignored. Both the input file and `.env.proxy.test` are Git-ignored and omitted from the image. Create a **separate test Gmail account** (with IMAP access and an app password), copy `.env.proxy.test.example` to `.env.proxy.test`, edit it and set both local files to mode `600`. Do not run production and test workers against the same Gmail mailbox.
2. Build and draw in a new, empty test volume:

   ```sh
   docker compose -f compose.test.yaml build
   docker compose -f compose.test.yaml run --rm -T proxy-test \
     python email_proxy.py --db /data/test-proxy.sqlite3 test-draw --input /dev/stdin < test-input.txt
   docker compose -f compose.test.yaml run --rm proxy-test \
     python email_proxy.py --db /data/test-proxy.sqlite3 pending
   ```

   `test-draw` refuses an existing database, so rerunning it cannot silently reshuffle an active test. To start over, stop the test worker, **back up or remove only the test volume** with `docker compose -f compose.test.yaml down -v`, then draw again. Do not run `down -v` against `compose.yaml` (the production volume).
3. Optionally preview any pending token without sending: `docker compose -f compose.test.yaml run --rm proxy-test python email_proxy.py --db /data/test-proxy.sqlite3 preview --token PAIR_TOKEN --out /data/previews`. The `.eml` files stay in the private test volume. Once you have checked the input list and are ready to send real mail **to those test inboxes**, run:

   ```sh
   docker compose -f compose.test.yaml run --rm proxy-test \
     python email_proxy.py --db /data/test-proxy.sqlite3 test-send --confirm-send
   docker compose -f compose.test.yaml up -d proxy-test
   docker compose -f compose.test.yaml ps
   ```

   `test-send` queues the two opening messages for each pair via the test Gmail account. It skips sides already recorded as sent if retried. The worker resumes queued deliveries after an outage, polls that test account (including mail already marked read), and relays eligible replies within the separate Santa/recipient threads. Test-mode invitations and relays check the original file's address allowlist; `invite` cannot send from a test database, and `test-send` cannot send from a production database. Stop only this worker with `docker compose -f compose.test.yaml stop proxy-test`. An address correction requires a **new test draw and database**. SMTP/IMAP behavior and Raspberry Pi operation still need a real test with your accounts; offline tests alone cannot prove Gmail's threading.

For a local offline draw (no Gmail password needed), set `GMAIL_ADDRESS` to the dedicated test `@gmail.com` account and run `python3 email_proxy.py --db data/test-proxy.sqlite3 test-draw --input test-input.txt`. The resulting `data/` directory is Git-ignored. Do not run `test-send` unless you intend live Gmail delivery.

## Register a pair and start its two conversations

```sh
docker compose run --rm proxy python email_proxy.py add-pair \
  --santa santa@example.com --recipient santee@example.com --recipient-name 'Santee Name'
# Prints a 32-character pair token. This does not send email.

docker compose run --rm proxy python email_proxy.py invite --token PAIR_TOKEN
# Sends two initial messages. Repeating the command skips successfully sent ones.
```

To supply the details from **one** form response, export that row as a JSON object using the exact column headings, then register it through standard input (no contact details on the command line or in shell history):

```sh
docker compose run --rm -T proxy python email_proxy.py add-pair \
  --santa santa@example.com --form-row - < /secure/response.form-response.json
```

`email id` is the delivery address; `Email Address` is ignored. `Full Name` labels the giftee. `Address Line 1`, `Address Line 2`, `City`, `State`, `Country`, `Zip Code`, `Phone Number`, and `Additional Notes (Gift ideas, availability to receive etc)` appear **only in the Santa’s assignment** when populated. Preserve phone and ZIP values as JSON strings (including leading zeros). Keep the input JSON outside Git, mode `600`, and remove it when no longer needed. The relay stores the profile in its private SQLite volume. This is manual one-row registration; live Google Forms/Sheets syncing is not implemented.

The existing `mailtemplate.html` specifies a **$40 to $60** budget. The adapted HTML and plain-text assignment retain that confirmed budget, the prompt to send the gift promptly, and the holiday sign-off.

Register only confirmed pairings. `pending` lists active tokens that still need one or both invitations:

```sh
docker compose run --rm proxy python email_proxy.py pending
```

Each person's email is used both when they give a gift and when they receive one. A person therefore typically gets one assignment conversation and one recipient conversation (from different registered pairs). Only registered senders who reply to a message issued in the correct conversation can be routed. The relay additionally requires the **leading Gmail `Authentication-Results` header** to report aligned `dmarc=pass` for the sender's domain. Messages without that result remain unforwarded; ask the organizer to inspect the dedicated inbox if a legitimate reply does not route. This relies on Gmail inserting its own authentication result and stripping forged copies claiming to be Gmail. Attachment-bearing, HTML-only, automated, and oversized mail is not forwarded. The worker scans the entire INBOX, including already-read mail, and uses persisted IMAP UIDVALIDITY + UID records to avoid forwarding a processed reply again.

## Recover after an outage

Keep the same Gmail account and persistent SQLite volume; do **not** redraw or delete the volume. The worker resumes explicitly queued invitations and relays at startup and on later polls. Messages that failed before SMTP submission are retried with a short backoff. A registered pair that was *never* invited does not send merely because the worker restarts.

```sh
docker compose up -d proxy
docker compose run --rm proxy python email_proxy.py outbox-status
# To explicitly begin every still-uninvited production pair (live sends):
docker compose run --rm proxy python email_proxy.py resume-all --confirm-send
```

For test mode, substitute `docker compose -f compose.test.yaml run --rm proxy-test python email_proxy.py --db /data/test-proxy.sqlite3` for the `docker compose run --rm proxy python email_proxy.py` prefix. Use `test-send --confirm-send` rather than `resume-all` to activate an uninvited test draw.

The durable outbox stores each complete MIME message **before** attempting SMTP. If the process stops during an SMTP submission, its state becomes `uncertain`: the worker checks the test or production Gmail account's IMAP folder tagged `\\Sent` for an exact Message-ID and recipient match. A match records delivery without resending. **No match does not prove the message was not delivered**; it remains uncertain and will not be retried automatically. `outbox-status` lists these messages. After inspecting Gmail Sent and the recipient's mailbox, an operator can either run `resolve-uncertain --message-id '<ID>' --mark-sent` to record a confirmed delivery, or `resolve-uncertain --message-id '<ID>' --retry --confirm-duplicate-risk` to schedule another attempt. The latter can send a duplicate. These commands do not themselves contact the recipient; the running worker handles the queued retry. Keep outbox output private: it includes addresses and message IDs. Back up the SQLite volume before manual resolution. No email transport can make the SMTP acceptance and local SQLite update one atomic transaction.

## Correct a person's address and restart affected conversations

**Stop the worker first** to avoid a reply being processed during an address change. Make a backup of the persistent volume before changing a live event.

```sh
docker compose stop proxy
docker compose run --rm proxy python email_proxy.py update-email \
  --old incorrect@example.com --new corrected@example.com
# Prints a new pair token for every affected conversation; sends nothing.
docker compose run --rm proxy python email_proxy.py pending
# Run invite for each new token returned above:
docker compose run --rm proxy python email_proxy.py invite --token NEW_PAIR_TOKEN
docker compose up -d
```

The update atomically retires every active pair involving the old address and creates replacement pairs with fresh reply addresses and message IDs. Old reply threads stop routing immediately; new invitations open new threads. An email already delivered to the wrong address **cannot be recalled**. Pending old-pair outbox items are cancelled rather than sent to a retired address; ambiguous deliveries still require inspection. Treat pair tokens, outbox status, and the SQLite volume as private because they map participants and conversation identities.

## Limitations and safety

- This hides participant email addresses from the messages the relay composes, **not** from the organizer or Gmail. Quoted content, signatures, other identifying text, and a compromised mailbox can reveal or impersonate someone. Gmail's aligned DMARC result authenticates a **domain**, not an individual address or human; even this check is not proof of the person's identity.
- SMTP acceptance and SQLite persistence cannot be atomic. The worker holds ambiguous deliveries for Sent-mail reconciliation or operator review instead of blindly resending; a manual `--retry` may still duplicate a delivered message. Delivery is **not exactly once**.
- Gmail or an email client may rewrite/omit reply headers; the strict reply-chain check will then leave that message unforwarded. Inspect the dedicated inbox when someone reports a missing reply. Validate actual Gmail behavior with two test mailboxes before a real draw.
- The repository already tracks historical CSVs and a virtual environment containing participant details. `.gitignore` and `.dockerignore` protect *new* credentials and build context but **do not remove data already committed to Git history**. That cleanup is a separate privacy task.
- No Google Sheet/Forms read or write is included in this PR. The organizer registers pairs manually until those integrations are built.

Run the offline test suite with `python3 -m unittest discover -s tests -v`.
