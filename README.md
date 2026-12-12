# Secret Santa Gmail relay

A small, persistent, **manual-pair** email relay. The historical draw sheet and Google Forms are **not yet connected**. The old `ss.py` draw script remains for reference, but its SendGrid sender has been disabled; use this relay's commands instead of `ss.py` to send mail.

For each registered pair, two plain-text messages start separate conversations:

- The Santa gets **Your Secret Santa assignment**, naming their santee. Reply to that message to reach the santee.
- The recipient gets **Message your Secret Santa**. Reply to that message to reach their Santa.

The relay sends through Gmail SMTP, polls the same dedicated Gmail account through IMAP, checks the sender and reply-chain headers, and creates a fresh message in the *other person's* conversation. It does not forward original mail headers. New messages merely addressed to a relay alias are not accepted. SMTP reply headers and matching subjects encourage two Gmail conversations, but no SMTP-based app can guarantee how Gmail or another mail client visually groups threads.

## Setup on a Raspberry Pi or other Docker host

1. Create a **dedicated personal `@gmail.com` account**. Enable 2-Step Verification and create an app password for this app. Google recommends OAuth where practical; app passwords may be unavailable for some account configurations. Do not use your primary personal mailbox.
2. Install Docker Engine and the Compose plugin on the Pi. Clone the repo. Copy `.env.proxy.example` to `.env.proxy`; edit it with the dedicated address and app password. Keep `.env.proxy` private (`chmod 600 .env.proxy`); **do not commit or paste the password**. This file is ignored by Git and omitted from the Docker build context.
3. Run `docker compose build` and `docker compose up -d`. The worker needs outbound access to `imap.gmail.com:993` and `smtp.gmail.com:465`; no incoming ports are published. Compose uses a persistent named volume for SQLite and restarts the worker unless stopped.
4. Confirm worker status with `docker compose ps` and `docker compose logs proxy`. It will not send invitations until explicitly requested.

Python 3.12 can run the same commands without Docker (the proxy uses only the standard library). Set `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` and optionally `PROXY_DB` in your shell; use `python3 email_proxy.py ...` in place of the Compose commands below. Do not put passwords on the command line.

## Register a pair and start its two conversations

```sh
docker compose run --rm proxy python email_proxy.py add-pair \
  --santa santa@example.com --recipient santee@example.com --recipient-name 'Santee Name'
# Prints a 32-character pair token. This does not send email.

docker compose run --rm proxy python email_proxy.py invite --token PAIR_TOKEN
# Sends two initial messages. Repeating the command skips successfully sent ones.
```

Register only confirmed pairings. `pending` lists active tokens that still need one or both invitations:

```sh
docker compose run --rm proxy python email_proxy.py pending
```

Each person's email is used both when they give a gift and when they receive one. A person therefore typically gets one assignment conversation and one recipient conversation (from different registered pairs). Only registered senders who reply to a message issued in the correct conversation can be routed. The relay additionally requires the **leading Gmail `Authentication-Results` header** to report aligned `dmarc=pass` for the sender's domain. Messages without that result stay unread; ask the organizer to inspect the dedicated inbox if a legitimate reply does not route. This relies on Gmail inserting its own authentication result and stripping forged copies claiming to be Gmail. Attachment-bearing, HTML-only, automated, and oversized mail is not forwarded; it remains unread for operator inspection. Avoid reading or marking legitimate relay replies as read before the worker sees them, because this version polls unread INBOX messages only.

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

The update atomically retires every active pair involving the old address and creates replacement pairs with fresh reply addresses and message IDs. Old reply threads stop routing immediately; new invitations open new threads. An email already delivered to the wrong address **cannot be recalled**. If an invitation fails partway through, use `pending` and repeat `invite`; only unfinished sides are retried. Treat pair tokens and the SQLite volume as private because they map participants and conversation identities.

## Limitations and safety

- This hides participant email addresses from the messages the relay composes, **not** from the organizer or Gmail. Quoted content, signatures, other identifying text, and a compromised mailbox can reveal or impersonate someone. Gmail's aligned DMARC result authenticates a **domain**, not an individual address or human; even this check is not proof of the person's identity.
- SMTP acceptance followed by a crash before SQLite records completion can produce a duplicate after retry. Delivery is retryable, **not exactly once**.
- Gmail or an email client may rewrite/omit reply headers; the strict reply-chain check will then leave that message unforwarded. Inspect the dedicated inbox when someone reports a missing reply. Validate actual Gmail behavior with two test mailboxes before a real draw.
- The repository already tracks historical CSVs and a virtual environment containing participant details. `.gitignore` and `.dockerignore` protect *new* credentials and build context but **do not remove data already committed to Git history**. That cleanup is a separate privacy task.
- No Google Sheet/Forms read or write is included in this PR. The organizer registers pairs manually until those integrations are built.

Run the offline test suite with `python3 -m unittest discover -s tests -v`.
