"""Protocol-level integration tests: real smtplib/imaplib, loopback servers only.

No Gmail credentials, Internet access, or participant addresses are used.
"""
import email
import imaplib
import socketserver
import smtplib
import ssl
import subprocess
import tempfile
import threading
import unittest
from email.message import EmailMessage
from email.policy import default
from pathlib import Path
from typing import cast
from unittest.mock import patch

from email_proxy import (ProxyStore, draw_test_pairs, poll_once, reconcile_uncertain,
                         resume_pending, send_test_invitations, smtp_send)


class LoopbackServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalSMTPServer(LoopbackServer):
    tls: ssl.SSLContext
    sent: list
    envelopes: list[tuple[str, tuple[str, ...]]]
    auth_count: int
    guard: threading.Lock
    reject_recipients: bool


class LocalIMAPServer(LoopbackServer):
    smtp: LocalSMTPServer
    inbox: dict[int, bytes]
    guard: threading.Lock


class SMTPHandler(socketserver.StreamRequestHandler):
    def setup(self):
        self.request = cast(LocalSMTPServer, self.server).tls.wrap_socket(self.request, server_side=True)
        super().setup()

    def finish(self):
        try:
            super().finish()
        finally:
            self.request.close()

    def handle(self):
        server = cast(LocalSMTPServer, self.server)
        authenticated = False
        sender = None
        recipients = []
        self.reply('220 localhost ESMTP')
        while line := self.rfile.readline():
            command = line.decode('utf-8', 'replace').strip()
            upper = command.upper()
            if upper.startswith('EHLO '):
                self.reply('250-localhost')
                self.reply('250-AUTH PLAIN')
                self.reply('250 SIZE 1000000')
            elif upper.startswith('AUTH PLAIN '):
                authenticated = True
                with server.guard:
                    server.auth_count += 1
                self.reply('235 authenticated')
            elif upper.startswith('MAIL FROM:'):
                if not authenticated:
                    self.reply('530 authenticate first')
                    continue
                sender = command[10:].split(' ', 1)[0].strip('<>')
                recipients = []
                self.reply('250 accepted')
            elif upper.startswith('RCPT TO:'):
                if sender is None:
                    self.reply('503 MAIL required')
                elif server.reject_recipients:
                    self.reply('550 refused')
                else:
                    recipients.append(command[8:].strip('<>'))
                    self.reply('250 accepted')
            elif upper == 'DATA':
                if sender is None or not recipients:
                    self.reply('503 MAIL and accepted RCPT required')
                    continue
                self.reply('354 end with a dot')
                payload = bytearray()
                while True:
                    part = self.rfile.readline()
                    if part in (b'.\r\n', b'.\n', b''):
                        break
                    payload.extend(part[1:] if part.startswith(b'..') else part)
                message = email.message_from_bytes(bytes(payload), policy=default)
                with server.guard:
                    server.sent.append(message)
                    server.envelopes.append((sender, tuple(recipients)))
                sender = None
                recipients = []
                self.reply('250 stored')
            elif upper == 'QUIT':
                self.reply('221 goodbye')
                break
            else:
                self.reply('500 unexpected command')

    def reply(self, line):
        self.wfile.write((line + '\r\n').encode('ascii'))
        self.wfile.flush()


class IMAPHandler(socketserver.StreamRequestHandler):
    def handle(self):
        server = cast(LocalIMAPServer, self.server)
        self.reply('* OK local IMAP ready')
        mailbox = None
        while line := self.rfile.readline():
            parts = line.decode('utf-8', 'replace').strip().split(' ', 2)
            if len(parts) < 2:
                continue
            tag, command = parts[:2]
            args = parts[2] if len(parts) == 3 else ''
            action = command.upper()
            upper = args.upper()
            if action == 'CAPABILITY':
                self.reply('* CAPABILITY IMAP4rev1 UIDPLUS')
                self.reply(f'{tag} OK capabilities')
            elif action == 'LOGIN':
                self.reply(f'{tag} OK logged in')
            elif action in ('SELECT', 'EXAMINE'):
                if args in ('INBOX', '"INBOX"'):
                    mailbox = 'INBOX'
                elif args == '"[Gmail]/Sent Mail"':
                    mailbox = '[Gmail]/Sent Mail'
                else:
                    self.reply(f'{tag} NO unknown or unquoted mailbox')
                    continue
                self.reply('* FLAGS (\\Seen)')
                self.reply('* OK [UIDVALIDITY 777] stable')
                self.reply(f'* {len(server.inbox) if mailbox == "INBOX" else len(server.smtp.sent)} EXISTS')
                self.reply(f'{tag} OK selected')
            elif action == 'LIST':
                self.reply('* LIST (\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"')
                self.reply(f'{tag} OK listed')
            elif action == 'UID' and upper.startswith('SEARCH '):
                if mailbox == 'INBOX':
                    with server.guard:
                        ids = list(server.inbox)
                elif mailbox == '[Gmail]/Sent Mail':
                    with server.smtp.guard:
                        ids = list(range(900, 900 + len(server.smtp.sent)))
                else:
                    ids = []
                if 'HEADER MESSAGE-ID ' in upper:
                    if mailbox != '[Gmail]/Sent Mail':
                        self.reply(f'{tag} NO search is only available in Sent')
                        continue
                    search = args.split('HEADER Message-ID ', 1)[-1].strip('"')
                    with server.smtp.guard:
                        ids = [900 + index for index, message in enumerate(server.smtp.sent)
                               if message['Message-ID'] == search]
                self.reply('* SEARCH ' + ' '.join(map(str, ids)))
                self.reply(f'{tag} OK search done')
            elif action == 'UID' and upper.startswith('FETCH '):
                uid = int(args.split(' ', 1)[1].split(' ', 1)[0])
                if mailbox == 'INBOX':
                    with server.guard:
                        raw = server.inbox[uid]
                    descriptor = 'BODY[]'
                elif mailbox == '[Gmail]/Sent Mail':
                    with server.smtp.guard:
                        message = server.smtp.sent[uid - 900]
                    raw = (f'Message-ID: {message["Message-ID"]}\r\n'
                           f'To: {message["To"]}\r\n\r\n').encode()
                    descriptor = 'BODY[HEADER.FIELDS (MESSAGE-ID TO)]'
                else:
                    self.reply(f'{tag} NO select a mailbox before fetching')
                    continue
                self.wfile.write(f'* 1 FETCH (UID {uid} {descriptor} {{{len(raw)}}}\r\n'.encode())
                self.wfile.write(raw + b')\r\n')
                self.reply(f'{tag} OK fetch done')
            elif action == 'UID' and upper.startswith('STORE '):
                self.reply(f'{tag} OK stored')
            elif action == 'LOGOUT':
                self.reply('* BYE leaving')
                self.reply(f'{tag} OK logout done')
                break
            else:
                self.reply(f'{tag} BAD unexpected command')

    def reply(self, line):
        self.wfile.write((line + '\r\n').encode('ascii'))
        self.wfile.flush()


class LocalProtocolIntegration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        cert = Path(self.temp.name) / 'cert.pem'
        key = Path(self.temp.name) / 'key.pem'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                        '-days', '1', '-subj', '/CN=localhost', '-keyout', str(key),
                        '-out', str(cert)], check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        self.smtp = LocalSMTPServer(('127.0.0.1', 0), SMTPHandler)
        self.smtp.tls = tls
        self.smtp.sent = []
        self.smtp.envelopes = []
        self.smtp.auth_count = 0
        self.smtp.reject_recipients = False
        self.smtp.guard = threading.Lock()
        self.imap = LocalIMAPServer(('127.0.0.1', 0), IMAPHandler)
        self.imap.smtp = self.smtp
        self.imap.inbox = {}
        self.imap.guard = threading.Lock()
        for server in (self.smtp, self.imap):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(self.stop_server, server, thread)
        self.account = 'loopback-relay@gmail.com'
        self.addresses = ['elf1@example.test', 'elf2@example.test', 'elf3@example.test']
        self.db = Path(self.temp.name) / 'test.sqlite3'
        self.store = ProxyStore(self.db)
        self.store.add_test_draw(self.addresses, self.account,
                                 draw_test_pairs(self.addresses))
        real_smtp_ssl = __import__('smtplib').SMTP_SSL
        self.smtp_patch = patch('email_proxy.smtplib.SMTP_SSL',
                                side_effect=lambda *a, **kw: real_smtp_ssl(
                                    '127.0.0.1', self.smtp.server_address[1],
                                    timeout=kw.get('timeout', 10),
                                    context=ssl._create_unverified_context()))
        self.smtp_patch.start()
        self.addCleanup(self.smtp_patch.stop)

    @staticmethod
    def stop_server(server, thread):
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        if thread.is_alive():
            raise AssertionError('Loopback server thread failed to stop')

    def imap_factory(self, *args, **kwargs):
        return imaplib.IMAP4('127.0.0.1', self.imap.server_address[1], timeout=5)

    def send(self, message):
        smtp_send(self.account, 'loopback-only', message)

    def test_draw_invite_read_reply_relay_restart_and_sent_reconciliation(self):
        self.assertEqual(send_test_invitations(self.store, self.account, self.send), 6)
        with self.smtp.guard:
            invitations = list(self.smtp.sent)
        self.assertEqual(len(invitations), 6)
        self.assertEqual({m['To'] for m in invitations}, set(self.addresses))
        santa = next(m for m in invitations if m['Subject'] == 'Your Secret Santa assignment')
        reply = EmailMessage()
        reply['From'] = santa['To']
        reply['To'] = santa['Reply-To']
        reply['In-Reply-To'] = santa['Message-ID']
        reply['Authentication-Results'] = 'mx.google.com; dmarc=pass header.from=example.test'
        reply.set_content('A gift hint over local IMAP')
        with self.imap.guard:
            self.imap.inbox[42] = reply.as_bytes()
        poll_once(self.store, self.account, 'loopback-only', self.send, self.imap_factory)
        with self.smtp.guard:
            relayed = list(self.smtp.sent[6:])
        self.assertEqual(len(relayed), 1)
        self.assertIn(relayed[0]['To'], self.addresses)
        self.assertNotEqual(relayed[0]['To'], santa['To'])
        self.assertNotIn(santa['To'], relayed[0].as_string())
        self.assertEqual(relayed[0]['In-Reply-To'], next(
            m['Message-ID'] for m in invitations
            if m['To'] == relayed[0]['To'] and m['Subject'] == 'Message your Secret Santa'))
        self.assertIn('A gift hint over local IMAP', relayed[0].get_body(preferencelist=('plain',)).get_content())
        self.assertTrue(self.store.processed('777', '42'))

        recipient_opening = next(m for m in invitations
                                 if m['To'] == relayed[0]['To'] and m['Subject'] == 'Message your Secret Santa')
        recipient_reply = EmailMessage()
        recipient_reply['From'] = recipient_opening['To']
        recipient_reply['To'] = recipient_opening['Reply-To']
        recipient_reply['In-Reply-To'] = recipient_opening['Message-ID']
        recipient_reply['Authentication-Results'] = 'mx.google.com; dmarc=pass header.from=example.test'
        recipient_reply.set_content('Thank you from the giftee')
        with self.imap.guard:
            self.imap.inbox[43] = recipient_reply.as_bytes()
        poll_once(self.store, self.account, 'loopback-only', self.send, self.imap_factory)
        with self.smtp.guard:
            second_relay = self.smtp.sent[7]
        self.assertEqual(second_relay['To'], santa['To'])
        self.assertEqual(second_relay['In-Reply-To'], santa['Message-ID'])
        self.assertNotIn(recipient_opening['To'], second_relay.as_string())
        self.assertTrue(self.store.processed('777', '43'))

        restarted = ProxyStore(self.db)
        poll_once(restarted, self.account, 'loopback-only', self.send, self.imap_factory)
        with self.smtp.guard:
            self.assertEqual(len(self.smtp.sent), 8)
            self.assertEqual(self.smtp.auth_count, 8)
            self.assertEqual(self.smtp.envelopes, [
                (self.account, (message['To'],)) for message in self.smtp.sent])
        self.assertEqual(resume_pending(restarted, self.account, self.send), 0)
        self.assertEqual(reconcile_uncertain(restarted, self.account, 'loopback-only', self.imap_factory), 0)

    def test_sent_mailbox_requires_quoted_name(self):
        with self.imap_factory() as imap:
            imap.login(self.account, 'loopback-only')
            self.assertEqual(imap.select('[Gmail]/Sent Mail', readonly=True)[0], 'NO')
            self.assertEqual(imap.select('"[Gmail]/Sent Mail"', readonly=True)[0], 'OK')
            imap.logout()

    def test_pre_data_refusal_remains_pending_then_recovers_after_restart(self):
        self.smtp.reject_recipients = True
        with self.assertRaises(smtplib.SMTPRecipientsRefused):
            send_test_invitations(self.store, self.account, self.send)
        self.assertEqual(len(self.smtp.sent), 0)
        self.assertEqual(self.smtp.auth_count, 1)
        self.assertEqual(self.smtp.envelopes, [])
        statuses = self.store.db.execute(
            'SELECT status FROM outbox ORDER BY rowid').fetchall()
        self.assertEqual(statuses[0][0], 'pending')
        self.smtp.reject_recipients = False
        restarted = ProxyStore(self.db)
        with restarted.db:
            restarted.db.execute("UPDATE outbox SET next_attempt=0 WHERE status='pending'")
        self.assertEqual(resume_pending(restarted, self.account, self.send), 2)
        with self.smtp.guard:
            self.assertEqual(len(self.smtp.sent), 2)
        self.assertEqual(restarted.db.execute(
            "SELECT count(*) FROM outbox WHERE status='sent'").fetchone()[0], 2)

    def test_accepted_then_interrupted_is_reconciled_without_duplicate(self):
        def interrupted_send(message):
            self.send(message)
            raise KeyboardInterrupt('simulate process death after SMTP acceptance')

        with self.assertRaises(KeyboardInterrupt):
            send_test_invitations(self.store, self.account, interrupted_send)
        with self.smtp.guard:
            self.assertEqual(len(self.smtp.sent), 1)
            accepted_id = self.smtp.sent[0]['Message-ID']
        restarted = ProxyStore(self.db)
        self.assertEqual(reconcile_uncertain(
            restarted, self.account, 'loopback-only', self.imap_factory), 1)
        self.assertEqual(restarted.db.execute(
            'SELECT status FROM outbox WHERE message_id=?', (accepted_id,)).fetchone()[0], 'sent')
        self.assertEqual(resume_pending(restarted, self.account, self.send), 1)
        with self.smtp.guard:
            self.assertEqual(len(self.smtp.sent), 2)
            self.assertEqual([message['Message-ID'] for message in self.smtp.sent].count(accepted_id), 1)


if __name__ == '__main__':
    unittest.main()
