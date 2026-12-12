"""Two authorized reply chains per pair, transported by Gmail IMAP and SMTP."""
import argparse
import email
import fcntl
import imaplib
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import time
from email.message import EmailMessage
from contextlib import contextmanager
from email.policy import default
from email.utils import getaddresses, make_msgid, parseaddr
from pathlib import Path
from string import Template

LOG = logging.getLogger('secret_santa.proxy')
TOKEN = re.compile(r'[0-9a-f]{32}')
MESSAGE_IDS = re.compile(r'<[^<>\s]+>')
TEMPLATES = Path(__file__).resolve().parent / 'proxy_templates'
SUBJECTS = {'santa': 'Your Secret Santa assignment', 'recipient': 'Message your Secret Santa'}


def mailbox(value):
    """Single plain mailbox; no display names, lists or header separators."""
    if not isinstance(value, str) or any(c in value for c in '\r\n,<>'):
        raise ValueError('Expected one plain email address')
    name, parsed = parseaddr(value)
    if name or parsed != value or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
        raise ValueError('Expected one plain email address')
    return value.lower()


def gmail_account(value):
    value = mailbox(value)
    if not value.endswith('@gmail.com') or '+' in value.split('@')[0]:
        raise ValueError('Use the base address of a dedicated @gmail.com account')
    return value


def alias(account, token, side):
    account = gmail_account(account)
    if not TOKEN.fullmatch(token) or side not in ('santa', 'recipient'):
        raise ValueError('Invalid conversation address')
    suffix = 's' if side == 'santa' else 'r'
    return account.replace('@', f'+ss-{token}-{suffix}@')


class ProxyStore:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path = str(path) + '.lock'
        self.db = sqlite3.connect(path, timeout=10)
        self.db.execute('CREATE TABLE IF NOT EXISTS pairs (token TEXT PRIMARY KEY, santa TEXT NOT NULL, recipient TEXT NOT NULL, recipient_name TEXT NOT NULL, account TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)')
        self.db.execute('CREATE UNIQUE INDEX IF NOT EXISTS unique_active_pair ON pairs(santa, recipient) WHERE active=1')
        self.db.execute('CREATE TABLE IF NOT EXISTS processed (uidvalidity TEXT NOT NULL, uid TEXT NOT NULL, PRIMARY KEY(uidvalidity, uid))')
        self.db.execute('CREATE TABLE IF NOT EXISTS invitations (token TEXT NOT NULL, side TEXT NOT NULL, message_id TEXT NOT NULL UNIQUE, sent INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(token, side))')
        self.db.execute('CREATE TABLE IF NOT EXISTS outgoing (message_id TEXT PRIMARY KEY, token TEXT NOT NULL, side TEXT NOT NULL)')
        self.db.commit()

    @contextmanager
    def lock(self):
        """Cross-process lock held through SMTP send and the corresponding DB write."""
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def add_pair(self, santa, recipient, account, recipient_name):
        with self.lock():
            return self._add_pair(santa, recipient, account, recipient_name)

    def _add_pair(self, santa, recipient, account, recipient_name):
        santa, recipient, account = mailbox(santa), mailbox(recipient), gmail_account(account)
        recipient_name = recipient_name.strip()
        if not recipient_name or len(recipient_name) > 120 or any(c in recipient_name for c in '\r\n'):
            raise ValueError('Provide a short, one-line santee name')
        if santa == recipient or account in (santa, recipient):
            raise ValueError('Pair members must be distinct from each other and the relay account')
        row = self.db.execute('SELECT token, recipient_name, account FROM pairs WHERE santa=? AND recipient=? AND active=1', (santa, recipient)).fetchone()
        if row:
            if row[1] != recipient_name or row[2] != account:
                raise ValueError('Pair already exists with different details or relay account')
            return row[0]
        if self.db.execute('SELECT 1 FROM pairs WHERE account<>? LIMIT 1', (account,)).fetchone():
            raise ValueError('This database belongs to a different Gmail account')
        token = secrets.token_hex(16)
        with self.db:
            self.db.execute('INSERT INTO pairs VALUES (?, ?, ?, ?, ?, 1)', (token, santa, recipient, recipient_name, account))
        return token

    def lookup(self, token):
        if not TOKEN.fullmatch(token):
            return None
        return self.db.execute('SELECT santa, recipient, recipient_name, account FROM pairs WHERE token=? AND active=1', (token,)).fetchone()

    def update_email(self, old, new):
        """Retire all conversations involving old, create fresh unsent pairs atomically."""
        with self.lock():
            return self._update_email(old, new)

    def _update_email(self, old, new):
        old, new = mailbox(old), mailbox(new)
        if old == new:
            raise ValueError('The address has not changed')
        with self.db:
            affected = self.db.execute('SELECT token, santa, recipient, recipient_name, account FROM pairs WHERE active=1 AND (santa=? OR recipient=?)', (old, old)).fetchall()
            if not affected:
                raise ValueError('No active pair uses the old address')
            if new in {row[4] for row in affected}:
                raise ValueError('The relay mailbox cannot be a participant')
            if self.db.execute('SELECT 1 FROM pairs WHERE active=1 AND (santa=? OR recipient=?)', (new, new)).fetchone():
                raise ValueError('New address already belongs to an active participant')
            new_tokens = []
            for token, santa, recipient, recipient_name, account in affected:
                new_token = secrets.token_hex(16)
                self.db.execute('UPDATE pairs SET active=0 WHERE token=?', (token,))
                self.db.execute('INSERT INTO pairs VALUES (?, ?, ?, ?, ?, 1)',
                                (new_token, new if santa == old else santa,
                                 new if recipient == old else recipient, recipient_name, account))
                new_tokens.append(new_token)
        return new_tokens

    def invitation(self, token, side):
        return self.db.execute('SELECT message_id, sent FROM invitations WHERE token=? AND side=?', (token, side)).fetchone()

    def prepare_invitation(self, token, side):
        existing = self.invitation(token, side)
        if existing:
            return existing
        message_id = make_msgid(domain='gmail.com')
        with self.db:
            self.db.execute('INSERT INTO invitations VALUES (?, ?, ?, 0)', (token, side, message_id))
        return message_id, 0

    def mark_invited(self, token, side, message_id):
        with self.db:
            self.db.execute('UPDATE invitations SET sent=1 WHERE token=? AND side=?', (token, side))
            self.db.execute('INSERT OR IGNORE INTO outgoing VALUES (?, ?, ?)', (message_id, token, side))

    def recognizes(self, token, side, message_ids):
        if not message_ids:
            return False
        return bool(self.db.execute(
            'SELECT 1 FROM outgoing WHERE token=? AND side=? AND message_id IN (' + ','.join('?' for _ in message_ids) + ') LIMIT 1',
            (token, side, *message_ids)).fetchone())

    def record_outgoing(self, token, side, message_id):
        with self.db:
            self.db.execute('INSERT INTO outgoing VALUES (?, ?, ?)', (message_id, token, side))

    def pending_tokens(self):
        return [row[0] for row in self.db.execute(
            "SELECT p.token FROM pairs p WHERE p.active=1 AND "
            "(SELECT count(*) FROM invitations i WHERE i.token=p.token AND i.sent=1)<2 ORDER BY p.rowid")]

    def processed(self, validity, uid):
        return bool(self.db.execute('SELECT 1 FROM processed WHERE uidvalidity=? AND uid=?', (str(validity), str(uid))).fetchone())

    def mark_processed(self, validity, uid):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO processed VALUES (?, ?)', (str(validity), str(uid)))


def send_invitations(store, account, token, send):
    """Only an explicit operator command sends these initial emails."""
    with store.lock():
        return _send_invitations(store, account, token, send)


def _send_invitations(store, account, token, send):
    pair = store.lookup(token)
    if not pair or pair[3] != gmail_account(account):
        raise ValueError('Unknown or retired pair, or incorrect relay account')
    count = 0
    for side, target in (('santa', pair[0]), ('recipient', pair[1])):
        message_id, sent = store.prepare_invitation(token, side)
        if sent:
            continue
        message = EmailMessage()
        message['From'] = gmail_account(account)
        message['To'] = target
        message['Reply-To'] = alias(account, token, side)
        message['Message-ID'] = message_id
        message['Subject'] = SUBJECTS[side]
        template = (TEMPLATES / f'{side}.txt').read_text(encoding='utf-8')
        message.set_content(Template(template).substitute(recipient_name=pair[2]))
        send(message)
        store.mark_invited(token, side, message_id)
        count += 1
    return count


def text_body(message):
    if message.is_multipart():
        if any(part.get_content_disposition() == 'attachment' for part in message.walk()):
            return None
        for part in message.walk():
            if part.get_content_type() == 'text/plain' and not part.is_multipart():
                return part.get_content()
        return None
    if message.get_content_type() == 'text/plain':
        return message.get_content()
    return None


def authenticated_by_gmail(message, sender):
    """Require Gmail's leading aligned DMARC result from the IMAP inbox.

    This depends on Gmail stamping/stripping Authentication-Results correctly;
    it authenticates the domain, not a particular person or compromised inbox.
    """
    results = message.get_all('Authentication-Results', [])
    if not results or results[0].split(';', 1)[0].strip().lower() != 'mx.google.com':
        return False
    verdicts = [part for part in results[0].split(';')[1:]
                if re.match(r'\s*dmarc\s*=', part, re.IGNORECASE)]
    if len(verdicts) != 1:
        return False
    match = re.search(r'^\s*dmarc=pass\b[^;]*\bheader\.from=([a-z0-9.-]+)\b', verdicts[0], re.IGNORECASE)
    return bool(match and match.group(1).lower() == sender.rsplit('@', 1)[1])


def route_message(message, store, account, send):
    """Only route a registered participant's reply to an issued message."""
    with store.lock():
        return _route_message(message, store, account, send)


def _route_message(message, store, account, send):
    account = gmail_account(account)
    if any(message.get_all(h) for h in ('Auto-Submitted', 'List-Id', 'Resent-From')):
        return 'ignored'
    from_headers = message.get_all('From', [])
    if len(from_headers) != 1:
        return 'ignored'
    senders = getaddresses(from_headers)
    if len(senders) != 1:
        return 'ignored'
    try:
        sender = mailbox(senders[0][1])
    except ValueError:
        return 'ignored'
    if sender == account or not authenticated_by_gmail(message, sender):
        return 'ignored'
    recipients = getaddresses(message.get_all('To', []) + message.get_all('Cc', []))
    if len(recipients) != 1:
        return 'ignored'
    local = re.escape(account.split('@')[0])
    match = re.fullmatch(local + r'\+ss-([0-9a-f]{32})-([sr])@gmail\.com', recipients[0][1].lower())
    if not match:
        return 'ignored'
    token, side_letter = match.groups()
    side = 'santa' if side_letter == 's' else 'recipient'
    pair = store.lookup(token)
    if not pair or pair[3] != account or sender != pair[0 if side == 'santa' else 1]:
        return 'ignored'
    parent_headers = message.get_all('In-Reply-To', [])
    if len(parent_headers) != 1 or not MESSAGE_IDS.fullmatch(parent_headers[0].strip()):
        return 'ignored'
    if not store.recognizes(token, side, [parent_headers[0].strip()]):
        return 'ignored'
    target_side = 'recipient' if side == 'santa' else 'santa'
    target_thread = store.invitation(token, target_side)
    if not target_thread or not target_thread[1]:
        return 'ignored'
    body = text_body(message)
    if not body or len(body) > 100_000:
        return 'ignored'
    outgoing = EmailMessage()
    outgoing['From'] = account
    outgoing['To'] = pair[1 if side == 'santa' else 0]
    outgoing['Reply-To'] = alias(account, token, target_side)
    outgoing['Message-ID'] = make_msgid(domain='gmail.com')
    outgoing['In-Reply-To'] = target_thread[0]
    outgoing['References'] = target_thread[0]
    outgoing['Subject'] = SUBJECTS[target_side]
    outgoing.set_content(body)
    send(outgoing)
    store.record_outgoing(token, target_side, outgoing['Message-ID'])
    return 'forwarded'


def smtp_send(account, password, message):
    with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=30) as smtp:
        smtp.login(account, password)
        smtp.send_message(message)


def poll_once(store, account, password, send=None, imap_factory=None):
    """Fetch unread mail without marking it read until successful delivery."""
    account = gmail_account(account)
    send = send or (lambda message: smtp_send(account, password, message))
    imap_factory = imap_factory or imaplib.IMAP4_SSL
    with imap_factory('imap.gmail.com', 993, timeout=30) as imap:
        imap.login(account, password)
        status, _ = imap.select('INBOX')
        if status != 'OK':
            raise RuntimeError('Cannot select Gmail INBOX')
        validity_data = imap.response('UIDVALIDITY')[1]
        if not validity_data or not validity_data[0]:
            raise RuntimeError('Missing IMAP UIDVALIDITY')
        validity = validity_data[0].decode()
        status, data = imap.uid('SEARCH', None, 'UNSEEN')
        if status != 'OK' or not data or data[0] is None:
            raise RuntimeError('Cannot search Gmail INBOX')
        for uid in data[0].split():
            key = uid.decode()
            if store.processed(validity, key):
                imap.uid('STORE', uid, '+FLAGS.SILENT', '(\\Seen)')
                continue
            status, parts = imap.uid('FETCH', uid, '(BODY.PEEK[])')
            if status != 'OK' or not parts or not isinstance(parts[0], tuple):
                LOG.warning('Failed fetching IMAP UID %s', key)
                continue
            if len(parts[0][1]) > 200_000:
                LOG.warning('Skipping oversized IMAP UID %s', key)
                continue
            try:
                with store.lock():
                    # Another poller may have sent this UID while we were fetching it.
                    if store.processed(validity, key):
                        imap.uid('STORE', uid, '+FLAGS.SILENT', '(\\Seen)')
                        continue
                    message = email.message_from_bytes(parts[0][1], policy=default)
                    if _route_message(message, store, account, send) == 'forwarded':
                        store.mark_processed(validity, key)
                        status, _ = imap.uid('STORE', uid, '+FLAGS.SILENT', '(\\Seen)')
                        if status != 'OK':
                            LOG.warning('Could not mark UID %s read; database prevents replay', key)
            except Exception:
                LOG.exception('Failed forwarding UID %s; will retry', key)
        imap.logout()


def main():
    parser = argparse.ArgumentParser(description='Dedicated Gmail Secret Santa proxy')
    parser.add_argument('--db', default=os.getenv('PROXY_DB', 'data/proxy.sqlite3'))
    commands = parser.add_subparsers(dest='command', required=True)
    add = commands.add_parser('add-pair', help='Register a pair; sends no email')
    add.add_argument('--santa', required=True)
    add.add_argument('--recipient', required=True)
    add.add_argument('--recipient-name', required=True)
    invite = commands.add_parser('invite', help='Send or resume two initial email threads')
    invite.add_argument('--token', required=True)
    update = commands.add_parser('update-email', help='Retire old threads and register replacements; sends no email')
    update.add_argument('--old', required=True)
    update.add_argument('--new', required=True)
    commands.add_parser('pending', help='List active pair tokens still awaiting invitations')
    serve = commands.add_parser('serve', help='Poll Gmail and relay replies continuously')
    serve.add_argument('--interval', type=int, default=30)
    args = parser.parse_args()
    account = gmail_account(os.environ.get('GMAIL_ADDRESS', ''))
    store = ProxyStore(args.db)
    if args.command == 'add-pair':
        print(store.add_pair(args.santa, args.recipient, account, args.recipient_name))
    elif args.command == 'update-email':
        print('\n'.join(store.update_email(args.old, args.new)))
    elif args.command == 'pending':
        print('\n'.join(store.pending_tokens()))
    else:
        password = os.environ.get('GMAIL_APP_PASSWORD', '')
        if not password:
            parser.error('GMAIL_APP_PASSWORD is required for invite and serve')
        if args.command == 'invite':
            sent = send_invitations(store, account, args.token,
                                    lambda message: smtp_send(account, password, message))
            print(f'Sent {sent} invitation(s)')
            return
        if args.interval < 10:
            parser.error('Minimum polling interval is 10 seconds')
        logging.basicConfig(level=logging.INFO)
        while True:
            try:
                poll_once(store, account, password)
            except Exception:
                LOG.exception('Gmail poll failed; retrying')
            time.sleep(args.interval)


if __name__ == '__main__':
    main()
