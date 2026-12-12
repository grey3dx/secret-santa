"""Two authorized reply chains per pair, transported by Gmail IMAP and SMTP."""
import argparse
import email
import fcntl
import html
import imaplib
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import sys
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
HEADINGS = {'santa': 'A secret mission for you', 'recipient': 'A little note from the North Pole',
            'message': 'You have a Secret Santa message'}
FORM_PROFILE_FIELDS = {
    'Address Line 1': 'address_line_1', 'Address Line 2': 'address_line_2',
    'City': 'city', 'State': 'state', 'Country': 'country', 'Zip Code': 'zip_code',
    'Phone Number': 'phone_number',
    'Additional Notes (Gift ideas, availability to receive etc)': 'notes',
}


def normalize_profile(profile):
    if profile is None:
        return {}
    if not isinstance(profile, dict) or set(profile) - set(FORM_PROFILE_FIELDS.values()):
        raise ValueError('Unknown recipient profile fields')
    result = {}
    for key, value in profile.items():
        if value is None:
            value = ''
        if not isinstance(value, str):
            raise ValueError('Recipient profile fields must be strings')
        value = value.strip()
        if len(value) > (2000 if key == 'notes' else 200):
            raise ValueError('Recipient profile field is too long')
        if value:
            result[key] = value
    return result


def recipient_from_form_row(row):
    """Map one form response; 'Email Address' is not the delivery address."""
    if not isinstance(row, dict):
        raise ValueError('Expected a form response object')
    recipient = mailbox(row.get('email id', ''))
    name = row.get('Full Name', '')
    if not isinstance(name, str) or not name.strip():
        raise ValueError('Full Name is required')
    profile = normalize_profile({field: row.get(column, '')
                                 for column, field in FORM_PROFILE_FIELDS.items()})
    return recipient, name.strip(), profile


def format_profile(profile):
    """Return plain text and trusted HTML assembled from escaped profile values."""
    address = [profile.get('address_line_1', ''), profile.get('address_line_2', '')]
    city = ', '.join(filter(None, (profile.get('city'), profile.get('state'))))
    city = ' '.join(filter(None, (city, profile.get('zip_code'))))
    address.extend((city, profile.get('country', '')))
    address = [line for line in address if line]
    sections = []
    if address:
        sections.append(('Mailing address', '\n'.join(address)))
    if profile.get('phone_number'):
        sections.append(('Phone number', profile['phone_number']))
    if profile.get('notes'):
        sections.append(('Gift ideas / delivery notes', profile['notes']))
    plain = '\n\n'.join(f'{label}:\n{value}' for label, value in sections)
    rich = ''.join(
        '<p style="margin:20px 0 6px;font-size:12px;font-weight:bold;letter-spacing:1px;'
        'text-transform:uppercase;color:#9b3334;">' + html.escape(label) + '</p>'
        '<p style="margin:0;color:#333;">'
        + html.escape(value).replace('\n', '<br>') + '</p>'
        for label, value in sections)
    return plain, rich


def render_html(kind, profile=None, **values):
    """Only fixed template markup is trusted; all interpolated values are escaped."""
    if kind not in HEADINGS:
        raise ValueError('Unknown email template')
    safe = {key: html.escape(str(value), quote=True).replace('\n', '<br>')
            for key, value in values.items()}
    if kind == 'santa':
        safe['recipient_details'] = format_profile(normalize_profile(profile))[1]
        return Template((TEMPLATES.parent / 'mailtemplate.html').read_text(encoding='utf-8')).substitute(safe)
    fragment = Template((TEMPLATES / f'{kind}.html').read_text(encoding='utf-8')).substitute(safe)
    layout = (TEMPLATES / 'layout.html').read_text(encoding='utf-8')
    return Template(layout).substitute(title=HEADINGS[kind], content=fragment)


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


def parse_test_emails(text):
    """One plain email address per line; comments and empty lines are ignored."""
    if not isinstance(text, str) or len(text) > 20_000:
        raise ValueError('Test input is too large')
    addresses = []
    for line_number, line in enumerate(text.splitlines(), 1):
        value = line.strip()
        if not value or value.startswith('#'):
            continue
        try:
            addresses.append(mailbox(value))
        except ValueError as exc:
            raise ValueError(f'Invalid test email on line {line_number}') from exc
    if not 3 <= len(addresses) <= 200 or len(set(addresses)) != len(addresses):
        raise ValueError('Provide 3 to 200 unique test email addresses')
    return addresses


def draw_test_pairs(addresses):
    """Run the legacy shuffle with no historical exclusions for a test-only pool."""
    from generator import secret_santa
    addresses = list(addresses)
    if len(addresses) < 3 or len(set(addresses)) != len(addresses):
        raise ValueError('Provide at least three unique test participants')
    for _ in range(1000):
        potentials = {giver: [candidate for candidate in addresses if candidate != giver]
                      for giver in addresses}
        result = secret_santa(potentials)
        if (set(result) == set(addresses) and set(result.values()) == set(addresses)
                and all(giver != recipient and result[recipient] != giver
                        for giver, recipient in result.items())):
            return result
    raise ValueError('The shuffle could not produce a valid test assignment')


class ProxyStore:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path = str(path) + '.lock'
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        os.chmod(path, 0o600)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.execute("CREATE TABLE IF NOT EXISTS pairs (token TEXT PRIMARY KEY, santa TEXT NOT NULL, recipient TEXT NOT NULL, recipient_name TEXT NOT NULL, account TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, recipient_profile TEXT NOT NULL DEFAULT '{}')")
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if 'recipient_profile' not in {column[1] for column in self.db.execute('PRAGMA table_info(pairs)')}:
                self.db.execute("ALTER TABLE pairs ADD COLUMN recipient_profile TEXT NOT NULL DEFAULT '{}'")
        self.db.execute('CREATE UNIQUE INDEX IF NOT EXISTS unique_active_pair ON pairs(santa, recipient) WHERE active=1')
        self.db.execute('CREATE TABLE IF NOT EXISTS processed (uidvalidity TEXT NOT NULL, uid TEXT NOT NULL, PRIMARY KEY(uidvalidity, uid))')
        self.db.execute('CREATE TABLE IF NOT EXISTS invitations (token TEXT NOT NULL, side TEXT NOT NULL, message_id TEXT NOT NULL UNIQUE, sent INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(token, side))')
        self.db.execute('CREATE TABLE IF NOT EXISTS outgoing (message_id TEXT PRIMARY KEY, token TEXT NOT NULL, side TEXT NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS test_allowlist (email TEXT PRIMARY KEY)')
        self.db.execute('''CREATE TABLE IF NOT EXISTS outbox (
            message_id TEXT PRIMARY KEY, token TEXT NOT NULL, side TEXT NOT NULL,
            kind TEXT NOT NULL, payload BLOB NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            source_validity TEXT, source_uid TEXT, attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt REAL NOT NULL DEFAULT 0,
            UNIQUE(source_validity, source_uid))''')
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

    def add_pair(self, santa, recipient, account, recipient_name, recipient_profile=None):
        with self.lock():
            if self.test_addresses():
                raise ValueError('Test draw is immutable; start with a new test database')
            return self._add_pair(santa, recipient, account, recipient_name, recipient_profile)

    def _add_pair(self, santa, recipient, account, recipient_name, recipient_profile=None):
        santa, recipient, account = mailbox(santa), mailbox(recipient), gmail_account(account)
        recipient_name = recipient_name.strip()
        if not recipient_name or len(recipient_name) > 120 or any(c in recipient_name for c in '\r\n'):
            raise ValueError('Provide a short, one-line santee name')
        profile = json.dumps(normalize_profile(recipient_profile), ensure_ascii=False, sort_keys=True)
        if santa == recipient or account in (santa, recipient):
            raise ValueError('Pair members must be distinct from each other and the relay account')
        allowed = self.test_addresses()
        if allowed and (santa not in allowed or recipient not in allowed):
            raise ValueError('Test mode only allows listed addresses')
        row = self.db.execute('SELECT token, recipient_name, account, recipient_profile FROM pairs WHERE santa=? AND recipient=? AND active=1', (santa, recipient)).fetchone()
        if row:
            if row[1] != recipient_name or row[2] != account:
                raise ValueError('Pair already exists with different details or relay account')
            if recipient_profile is None or row[3] == profile:
                return row[0]
            if row[3] == '{}' and not self.db.execute(
                    'SELECT 1 FROM invitations WHERE token=?', (row[0],)).fetchone():
                with self.db:
                    self.db.execute('UPDATE pairs SET recipient_profile=? WHERE token=?',
                                    (profile, row[0]))
                return row[0]
            raise ValueError('Pair profile cannot be changed after registration or invitation')
        if self.db.execute('SELECT 1 FROM pairs WHERE account<>? LIMIT 1', (account,)).fetchone():
            raise ValueError('This database belongs to a different Gmail account')
        token = secrets.token_hex(16)
        with self.db:
            self.db.execute('INSERT INTO pairs (token, santa, recipient, recipient_name, account, recipient_profile) VALUES (?, ?, ?, ?, ?, ?)', (token, santa, recipient, recipient_name, account, profile))
        return token

    def lookup(self, token):
        if not TOKEN.fullmatch(token):
            return None
        return self.db.execute('SELECT santa, recipient, recipient_name, account, recipient_profile FROM pairs WHERE token=? AND active=1', (token,)).fetchone()

    def update_email(self, old, new):
        """Retire all conversations involving old, create fresh unsent pairs atomically."""
        with self.lock():
            return self._update_email(old, new)

    def _update_email(self, old, new):
        old, new = mailbox(old), mailbox(new)
        if old == new:
            raise ValueError('The address has not changed')
        allowed = self.test_addresses()
        if allowed and (old not in allowed or new not in allowed):
            raise ValueError('Test mode only allows listed addresses')
        with self.db:
            affected = self.db.execute('SELECT token, santa, recipient, recipient_name, account, recipient_profile FROM pairs WHERE active=1 AND (santa=? OR recipient=?)', (old, old)).fetchall()
            if not affected:
                raise ValueError('No active pair uses the old address')
            if new in {row[4] for row in affected}:
                raise ValueError('The relay mailbox cannot be a participant')
            if self.db.execute('SELECT 1 FROM pairs WHERE active=1 AND (santa=? OR recipient=?)', (new, new)).fetchone():
                raise ValueError('New address already belongs to an active participant')
            new_tokens = []
            for token, santa, recipient, recipient_name, account, profile in affected:
                new_token = secrets.token_hex(16)
                self.db.execute('UPDATE pairs SET active=0 WHERE token=?', (token,))
                self.db.execute('INSERT INTO pairs (token, santa, recipient, recipient_name, account, recipient_profile) VALUES (?, ?, ?, ?, ?, ?)',
                                (new_token, new if santa == old else santa,
                                 new if recipient == old else recipient, recipient_name, account, profile))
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

    def test_addresses(self):
        return [row[0] for row in self.db.execute('SELECT email FROM test_allowlist ORDER BY email')]

    def add_test_draw(self, addresses, account, draw):
        addresses = [mailbox(address) for address in addresses]
        account = gmail_account(account)
        if (len(addresses) < 3 or len(set(addresses)) != len(addresses)
                or account in addresses or set(draw) != set(addresses)
                or set(draw.values()) != set(addresses)
                or any(giver == recipient or draw[recipient] == giver
                       for giver, recipient in draw.items())):
            raise ValueError('Invalid test-only assignment')
        with self.lock(), self.db:
            if self.db.execute('SELECT 1 FROM pairs LIMIT 1').fetchone() or self.test_addresses():
                raise ValueError('Use a new, empty database for a test draw')
            self.db.executemany('INSERT INTO test_allowlist VALUES (?)',
                                ((address,) for address in addresses))
            for giver, recipient in draw.items():
                display_name = recipient.split('@', 1)[0].replace('.', ' ').replace('_', ' ')[:120]
                self.db.execute(
                    'INSERT INTO pairs (token, santa, recipient, recipient_name, account) VALUES (?, ?, ?, ?, ?)',
                    (secrets.token_hex(16), giver, recipient, display_name, account))

    def pending_tokens(self):
        return [row[0] for row in self.db.execute(
            "SELECT p.token FROM pairs p WHERE p.active=1 AND "
            "(SELECT count(*) FROM invitations i WHERE i.token=p.token AND i.sent=1)<2 ORDER BY p.rowid")]

    def processed(self, validity, uid):
        return bool(self.db.execute('SELECT 1 FROM processed WHERE uidvalidity=? AND uid=?', (str(validity), str(uid))).fetchone())

    def mark_processed(self, validity, uid):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO processed VALUES (?, ?)', (str(validity), str(uid)))


def build_invitation(pair, account, token, side, message_id=None):
    """Build one invitation; absent message ID means a non-replyable preview."""
    message = EmailMessage()
    message['From'] = gmail_account(account)
    message['To'] = pair[0 if side == 'santa' else 1]
    if message_id is not None:
        message['Reply-To'] = alias(account, token, side)
        message['Message-ID'] = message_id
    message['Subject'] = SUBJECTS[side]
    template = (TEMPLATES / f'{side}.txt').read_text(encoding='utf-8')
    profile = json.loads(pair[4]) if side == 'santa' else {}
    plain_details, _ = format_profile(profile)
    message.set_content(Template(template).substitute(
        recipient_name=pair[2], recipient_details=plain_details))
    message.add_alternative(render_html(side, recipient_name=pair[2], profile=profile),
                            subtype='html')
    return message


def preview_invitations(store, account, token, out):
    """Save private, non-replyable EML previews without changing relay state."""
    pair = store.lookup(token)
    if not pair or pair[3] != gmail_account(account):
        raise ValueError('Unknown or retired pair, or incorrect relay account')
    out = Path(out)
    out.mkdir(mode=0o700)
    for side in ('santa', 'recipient'):
        message = build_invitation(pair, account, token, side)
        path = out / f'{side}.eml'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(message.as_bytes())
    return out


class DeliveryUncertain(Exception):
    """The SMTP DATA operation may have completed; do not blindly retry."""


def queue_outbound(store, token, side, kind, message, source=None):
    """Persist the exact MIME bytes before attempting external delivery."""
    raw = message.as_bytes()
    if len(raw) > 500_000:
        raise ValueError('Outgoing message is too large')
    with store.db:
        store.db.execute('''INSERT OR IGNORE INTO outbox
            (message_id, token, side, kind, payload, source_validity, source_uid)
            VALUES (?, ?, ?, ?, ?, ?, ?)''',
            (message['Message-ID'], token, side, kind, raw,
             source[0] if source else None, source[1] if source else None))
    if source:
        row = store.db.execute('SELECT message_id FROM outbox WHERE source_validity=? AND source_uid=?', source).fetchone()
        return row[0]
    return message['Message-ID']


def deliver_outbound(store, account, message_id, send, *, force=False):
    """Call while holding store.lock; never retry an ambiguous attempt automatically."""
    row = store.db.execute('''SELECT token, side, kind, payload, status,
                             source_validity, source_uid, attempts, next_attempt
                             FROM outbox WHERE message_id=?''', (message_id,)).fetchone()
    if not row:
        raise ValueError('Unknown outbound message')
    token, side, kind, raw, status, validity, uid, attempts, next_attempt = row
    if status in ('sent', 'cancelled', 'uncertain'):
        return 0
    if status == 'sending':
        with store.db:
            store.db.execute("UPDATE outbox SET status='uncertain' WHERE message_id=?", (message_id,))
        return 0
    if not force and next_attempt > time.time():
        return 0
    pair = store.lookup(token)
    account = gmail_account(account)
    message = email.message_from_bytes(raw, policy=default)
    expected_to = pair[0 if side == 'santa' else 1] if pair else None
    allowed = store.test_addresses()
    if (not pair or pair[3] != account or (allowed and expected_to not in allowed)
            or message['To'] != expected_to or message['From'] != account
            or message['Reply-To'] != alias(account, token, side)
            or message['Message-ID'] != message_id or kind not in ('invite', 'relay')):
        with store.db:
            store.db.execute("UPDATE outbox SET status='cancelled' WHERE message_id=?", (message_id,))
        return 0
    with store.db:
        store.db.execute("UPDATE outbox SET status='sending', attempts=attempts+1 WHERE message_id=?", (message_id,))
    try:
        send(message)
    except DeliveryUncertain:
        with store.db:
            store.db.execute("UPDATE outbox SET status='uncertain' WHERE message_id=?", (message_id,))
        raise
    except Exception:
        with store.db:
            store.db.execute("UPDATE outbox SET status='pending', next_attempt=? WHERE message_id=?",
                             (time.time() + min(300, 2 ** min(attempts + 1, 8)), message_id))
        raise
    mark_delivered(store, message_id)
    return 1


def mark_delivered(store, message_id):
    row = store.db.execute('''SELECT token, side, kind, source_validity, source_uid
                              FROM outbox WHERE message_id=?''', (message_id,)).fetchone()
    if not row:
        raise ValueError('Unknown outbound message')
    token, side, kind, validity, uid = row
    with store.db:
        store.db.execute("UPDATE outbox SET status='sent' WHERE message_id=?", (message_id,))
        if kind == 'invite':
            store.db.execute('UPDATE invitations SET sent=1 WHERE token=? AND side=? AND message_id=?',
                             (token, side, message_id))
        store.db.execute('INSERT OR IGNORE INTO outgoing VALUES (?, ?, ?)', (message_id, token, side))
        if validity is not None and uid is not None:
            store.db.execute('INSERT OR IGNORE INTO processed VALUES (?, ?)', (validity, uid))


def reconcile_uncertain(store, account, password, imap_factory=None):
    """Confirm ambiguous sends in Gmail Sent; absence is never proof of failure."""
    with store.lock():
        with store.db:
            store.db.execute("UPDATE outbox SET status='uncertain' WHERE status='sending'")
        rows = store.db.execute(
            "SELECT message_id, payload FROM outbox WHERE status='uncertain'").fetchall()
        if not rows:
            return 0
        account = gmail_account(account)
        imap_factory = imap_factory or imaplib.IMAP4_SSL
        with imap_factory('imap.gmail.com', 993, timeout=30) as imap:
            imap.login(account, password)
            status, folders = imap.list()
            if status != 'OK' or not folders:
                raise RuntimeError('Cannot locate Gmail Sent folder')
            sent_folder = None
            for line in folders:
                match = re.fullmatch(rb'\(([^)]*)\)\s+"[^"]+"\s+(.+)', line or b'')
                if match and b'\\Sent' in match.group(1).split():
                    sent_folder = match.group(2).decode('ascii')
                    break
            if sent_folder is None or imap.select(sent_folder, readonly=True)[0] != 'OK':
                raise RuntimeError('Cannot open Gmail Sent folder')
            count = 0
            for message_id, payload in rows:
                original = email.message_from_bytes(payload, policy=default)
                status, data = imap.uid('SEARCH', None, 'HEADER', 'Message-ID',
                                        '"' + message_id + '"')
                if status != 'OK' or not data or data[0] is None:
                    raise RuntimeError('Cannot search Gmail Sent folder')
                for uid in data[0].split():
                    status, parts = imap.uid('FETCH', uid,
                        '(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID TO)])')
                    if status != 'OK' or not parts or not isinstance(parts[0], tuple):
                        continue
                    if len(parts[0][1]) > 8192:
                        continue
                    found = email.message_from_bytes(parts[0][1], policy=default)
                    if (len(found.get_all('Message-ID', [])) == 1
                            and found['Message-ID'].strip() == message_id
                            and len(found.get_all('To', [])) == 1
                            and found['To'] == original['To']):
                        mark_delivered(store, message_id)
                        count += 1
                        break
            imap.logout()
            return count


def resolve_uncertain(store, message_id, resolution):
    """Operator-only decision after inspecting Sent and the intended recipient."""
    if not MESSAGE_IDS.fullmatch(message_id) or resolution not in ('retry', 'sent'):
        raise ValueError('Invalid outbound message or resolution')
    with store.lock():
        row = store.db.execute('SELECT status FROM outbox WHERE message_id=?',
                               (message_id,)).fetchone()
        if not row or row[0] != 'uncertain':
            raise ValueError('Only uncertain outbound messages can be resolved')
        if resolution == 'sent':
            mark_delivered(store, message_id)
        else:
            with store.db:
                store.db.execute("UPDATE outbox SET status='pending', next_attempt=0 WHERE message_id=?",
                                 (message_id,))


def resume_pending(store, account, send):
    """Recover explicitly queued work, excluding messages with uncertain delivery."""
    with store.lock():
        # An explicit invite in an older DB (or a crash between reservation and
        # queueing) is authorization to complete both opening conversations.
        active = [row[0] for row in store.db.execute(
            '''SELECT DISTINCT i.token FROM invitations i JOIN pairs p ON p.token=i.token
               WHERE p.active=1 AND EXISTS (
                   SELECT 1 FROM invitations j WHERE j.token=i.token)
               AND (SELECT count(*) FROM invitations k WHERE k.token=i.token AND k.sent=1)<2''')]
        for token in active:
            queue_invitations(store, account, token)
        with store.db:
            store.db.execute("UPDATE outbox SET status='uncertain' WHERE status='sending'")
        ids = [row[0] for row in store.db.execute(
            "SELECT message_id FROM outbox WHERE status='pending' AND next_attempt<=? ORDER BY rowid",
            (time.time(),))]
        count = 0
        for message_id in ids:
            try:
                count += deliver_outbound(store, account, message_id, send)
            except Exception:
                LOG.exception('Queued delivery failed for %s', message_id)
        return count


def send_invitations(store, account, token, send):
    """Only an explicit operator command sends these initial emails."""
    with store.lock():
        return _send_invitations(store, account, token, send)


def queue_invitations(store, account, token):
    pair = store.lookup(token)
    if not pair or pair[3] != gmail_account(account):
        raise ValueError('Unknown or retired pair, or incorrect relay account')
    allowed = store.test_addresses()
    if allowed and (pair[0] not in allowed or pair[1] not in allowed):
        raise ValueError('Test mode only allows listed addresses')
    ids = []
    for side in ('santa', 'recipient'):
        message_id, sent = store.prepare_invitation(token, side)
        if not sent:
            message = build_invitation(pair, account, token, side, message_id)
            queue_outbound(store, token, side, 'invite', message)
            ids.append(message_id)
    return ids


def _send_invitations(store, account, token, send):
    return sum(deliver_outbound(store, account, message_id, send, force=True)
               for message_id in queue_invitations(store, account, token))


def send_all_invitations(store, account, send):
    """Explicitly queue all production invitations before attempting any sends."""
    with store.lock():
        if store.test_addresses():
            raise ValueError('Test database: use test-send instead')
        for token in store.pending_tokens():
            queue_invitations(store, account, token)
        with store.db:
            store.db.execute("UPDATE outbox SET next_attempt=0 WHERE kind='invite' AND status='pending'")
    return resume_pending(store, account, send)


def send_test_invitations(store, account, send):
    """Explicitly send only invitations from a test-only database."""
    if not store.test_addresses():
        raise ValueError('This database has no test allowlist')
    return sum(send_invitations(store, account, token, send)
               for token in store.pending_tokens())


def text_body(message):
    """Prefer an actual plain-text MIME part; HTML visibility is not safely inferable."""
    if any(part.get_content_disposition() == 'attachment' or part.get_filename() is not None
           or part.get_content_maintype() == 'message' for part in message.walk()):
        return None
    for part in message.walk():
        if part.get_content_type() == 'text/plain' and not part.is_multipart():
            content = part.get_content()
            if content.strip():
                return content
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


def _route_message(message, store, account, send, source=None):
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
    if source:
        existing = store.db.execute(
            'SELECT message_id FROM outbox WHERE source_validity=? AND source_uid=?', source).fetchone()
        if existing:
            deliver_outbound(store, account, existing[0], send)
            status = store.db.execute('SELECT status FROM outbox WHERE message_id=?', existing).fetchone()[0]
            return 'forwarded' if status == 'sent' else 'queued'
    allowed = store.test_addresses()
    if allowed and (pair[0] not in allowed or pair[1] not in allowed):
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
    plain_template = (TEMPLATES / 'message.txt').read_text(encoding='utf-8')
    outgoing.set_content(Template(plain_template).substitute(message=body))
    outgoing.add_alternative(render_html('message', message=body), subtype='html')
    if len(outgoing.as_bytes()) > 500_000:
        return 'ignored'
    message_id = queue_outbound(store, token, target_side, 'relay', outgoing, source)
    deliver_outbound(store, account, message_id, send)
    status = store.db.execute('SELECT status FROM outbox WHERE message_id=?', (message_id,)).fetchone()[0]
    return 'forwarded' if status == 'sent' else 'queued'


def smtp_send(account, password, message):
    data_started = False
    try:
        with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=30) as smtp:
            smtp.login(account, password)
            data_started = True
            refused = smtp.send_message(message)
    except Exception as exc:
        if isinstance(exc, (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused)):
            # smtplib raises these at MAIL FROM / RCPT TO, before DATA.
            raise
        if data_started:
            raise DeliveryUncertain('SMTP submission may have been accepted') from exc
        raise
    if refused:
        raise OSError('SMTP refused the destination mailbox')


def poll_once(store, account, password, send=None, imap_factory=None):
    """Scan all inbox mail; SQLite tracks handled UIDs even if someone reads them."""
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
        status, data = imap.uid('SEARCH', None, 'ALL')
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
                    if _route_message(message, store, account, send, (validity, key)) == 'forwarded':
                        store.mark_processed(validity, key)
                        status, _ = imap.uid('STORE', uid, '+FLAGS.SILENT', '(\\Seen)')
                        if status != 'OK':
                            LOG.warning('Could not mark UID %s read; database prevents replay', key)
            except Exception:
                LOG.exception('Failed forwarding UID %s; will retry', key)
        imap.logout()


def main():
    parser = argparse.ArgumentParser(description='Dedicated Gmail Secret Santa proxy')
    parser.add_argument('--db', default=None, help='SQLite path (required for test-draw)')
    commands = parser.add_subparsers(dest='command', required=True)
    test_draw = commands.add_parser('test-draw', help='Shuffle a test-only email list into a new isolated database')
    test_draw.add_argument('--input', required=True, help='text file: one test email address per line')
    test_send = commands.add_parser('test-send', help='Send only to the test database allowlist')
    test_send.add_argument('--confirm-send', action='store_true', help='explicitly allow live Gmail sends')
    resume_all = commands.add_parser('resume-all', help='Queue and send all unsent production invitations')
    resume_all.add_argument('--confirm-send', action='store_true', help='explicitly allow live Gmail sends')
    add = commands.add_parser('add-pair', help='Register a pair; sends no email')
    add.add_argument('--santa', required=True)
    add.add_argument('--recipient')
    add.add_argument('--recipient-name')
    add.add_argument('--form-row', help="read one JSON form response from stdin (use '-')")
    invite = commands.add_parser('invite', help='Send or resume two initial email threads')
    invite.add_argument('--token', required=True)
    preview = commands.add_parser('preview', help='Save two private email previews; no Gmail or invitation state')
    preview.add_argument('--token', required=True)
    preview.add_argument('--out', required=True, help='new private directory for .eml files')
    update = commands.add_parser('update-email', help='Retire old threads and register replacements; sends no email')
    update.add_argument('--old', required=True)
    update.add_argument('--new', required=True)
    commands.add_parser('pending', help='List active pair tokens still awaiting invitations')
    commands.add_parser('outbox-status', help='List pending and ambiguous outgoing messages')
    resolve = commands.add_parser('resolve-uncertain', help='Resolve an ambiguous send after inspection')
    resolve.add_argument('--message-id', required=True)
    decision = resolve.add_mutually_exclusive_group(required=True)
    decision.add_argument('--retry', action='store_true', help='retry after checking Sent')
    decision.add_argument('--mark-sent', action='store_true', help='confirm delivery after checking Sent')
    resolve.add_argument('--confirm-duplicate-risk', action='store_true')
    serve = commands.add_parser('serve', help='Poll Gmail and relay replies continuously')
    serve.add_argument('--interval', type=int, default=30)
    args = parser.parse_args()
    account = gmail_account(os.environ.get('GMAIL_ADDRESS', ''))
    if args.command == 'test-draw':
        if not args.db or Path(args.db).exists():
            parser.error('test-draw requires --db pointing to a new, nonexistent test database')
        try:
            addresses = parse_test_emails(Path(args.input).read_text(encoding='utf-8'))
            draw = draw_test_pairs(addresses)
        except (OSError, UnicodeError, ValueError) as exc:
            parser.error(f'Invalid test input: {exc}')
        store = ProxyStore(args.db)
        store.add_test_draw(addresses, account, draw)
        print(f'Registered {len(addresses)} test pairs; no email sent')
        return
    store = ProxyStore(args.db or os.getenv('PROXY_DB', 'data/proxy.sqlite3'))
    if args.command == 'add-pair':
        if args.form_row is not None:
            if args.form_row != '-' or args.recipient or args.recipient_name:
                parser.error('Use --form-row - alone for recipient details from stdin')
            raw = sys.stdin.read(16_385)
            if len(raw) > 16_384:
                parser.error('Form response is too large')
            try:
                recipient, recipient_name, profile = recipient_from_form_row(json.loads(raw))
            except (ValueError, TypeError):
                parser.error('Invalid form response: check email id, Full Name and text fields')
        else:
            if not args.recipient or not args.recipient_name:
                parser.error('Provide --recipient and --recipient-name, or --form-row -')
            recipient, recipient_name, profile = args.recipient, args.recipient_name, None
        print(store.add_pair(args.santa, recipient, account, recipient_name, profile))
    elif args.command == 'update-email':
        print('\n'.join(store.update_email(args.old, args.new)))
    elif args.command == 'pending':
        print('\n'.join(store.pending_tokens()))
    elif args.command == 'outbox-status':
        rows = store.db.execute("SELECT message_id, kind, status, attempts, payload FROM outbox WHERE status!='sent' ORDER BY rowid")
        for message_id, kind, status, attempts, payload in rows:
            target = email.message_from_bytes(payload, policy=default)['To']
            print(f'{status}\t{kind}\t{attempts}\t{message_id}\t{target}')
    elif args.command == 'resolve-uncertain':
        if args.retry and not args.confirm_duplicate_risk:
            parser.error('Retrying ambiguous mail can duplicate delivery; pass --confirm-duplicate-risk')
        resolve_uncertain(store, args.message_id, 'retry' if args.retry else 'sent')
        print('Updated the outbox; a running worker will process pending mail')
    elif args.command == 'preview':
        print(preview_invitations(store, account, args.token, args.out))
    else:
        if args.command == 'invite' and store.test_addresses():
            parser.error('Test database: use test-send --confirm-send instead of invite')
        if args.command == 'test-send':
            if not args.db or not store.test_addresses() or not args.confirm_send:
                parser.error('test-send requires --db with a test draw and --confirm-send')
        if args.command == 'resume-all' and (not args.confirm_send or store.test_addresses()):
            parser.error('resume-all requires a production database and --confirm-send')
        password = os.environ.get('GMAIL_APP_PASSWORD', '')
        if not password:
            parser.error('GMAIL_APP_PASSWORD is required for invite and serve')
        if args.command == 'invite':
            sent = send_invitations(store, account, args.token,
                                    lambda message: smtp_send(account, password, message))
            print(f'Sent {sent} invitation(s)')
            return
        if args.command == 'test-send':
            sent = send_test_invitations(store, account,
                                         lambda message: smtp_send(account, password, message))
            print(f'Sent {sent} test invitation(s)')
            return
        if args.command == 'resume-all':
            sent = send_all_invitations(store, account,
                                        lambda message: smtp_send(account, password, message))
            print(f'Sent {sent} pending invitation(s); inspect outbox-status for failures')
            return
        if args.interval < 10:
            parser.error('Minimum polling interval is 10 seconds')
        logging.basicConfig(level=logging.INFO)
        while True:
            for action in (
                    lambda: resume_pending(store, account,
                                           lambda message: smtp_send(account, password, message)),
                    lambda: reconcile_uncertain(store, account, password),
                    lambda: poll_once(store, account, password)):
                try:
                    action()
                except Exception:
                    LOG.exception('Gmail recovery or poll failed; retrying')
            time.sleep(args.interval)


if __name__ == '__main__':
    main()
