import tempfile
import threading
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock

from email_proxy import ProxyStore, alias, route_message, send_invitations, poll_once


class ProxyTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'proxy.sqlite3'
        self.store = ProxyStore(self.path)
        self.account = 'santa.bot@gmail.com'
        self.token = self.store.add_pair('giver@example.com', 'gifted@example.com', self.account, 'Gifted')

    def invite(self):
        sent = []
        send_invitations(self.store, self.account, self.token, sent.append)
        return sent

    def incoming(self, invitation, sender, content='What would you like?'):
        message = EmailMessage()
        message['From'] = sender
        message['To'] = invitation['Reply-To']
        message['Subject'] = invitation['Subject']
        message['In-Reply-To'] = invitation['Message-ID']
        message['References'] = invitation['Message-ID']
        message['Authentication-Results'] = 'mx.google.com; dmarc=pass header.from=example.com'
        message.set_content(content)
        return message

    def test_two_invitations_have_distinct_threads_and_assignment_names_santee(self):
        santa, recipient = self.invite()
        self.assertNotEqual(santa['Reply-To'], recipient['Reply-To'])
        self.assertNotEqual(santa['Message-ID'], recipient['Message-ID'])
        self.assertIn('assignment', santa['Subject'].lower())
        self.assertIn('Gifted', santa.get_content())
        self.assertNotIn('gifted@example.com', santa.get_content())
        self.assertIn('reply', recipient.get_content().lower())
        self.assertNotIn('giver@example.com', recipient.as_string())

    def test_santa_reply_arrives_in_recipient_thread_without_sender_address(self):
        santa, recipient = self.invite()
        send = Mock()
        self.assertEqual(route_message(self.incoming(santa, 'giver@example.com'), self.store, self.account, send), 'forwarded')
        forwarded = send.call_args.args[0]
        self.assertEqual(forwarded['From'], self.account)
        self.assertEqual(forwarded['To'], 'gifted@example.com')
        self.assertEqual(forwarded['Reply-To'], recipient['Reply-To'])
        self.assertEqual(forwarded['In-Reply-To'], recipient['Message-ID'])
        self.assertEqual(forwarded['Subject'], recipient['Subject'])
        self.assertIn('What would you like?', forwarded.get_content())
        self.assertNotIn('giver@example.com', forwarded.as_string())

    def test_recipient_reply_arrives_in_santa_thread(self):
        santa, recipient = self.invite()
        send = Mock()
        self.assertEqual(route_message(self.incoming(recipient, 'gifted@example.com'), self.store, self.account, send), 'forwarded')
        forwarded = send.call_args.args[0]
        self.assertEqual(forwarded['To'], 'giver@example.com')
        self.assertEqual(forwarded['In-Reply-To'], santa['Message-ID'])
        self.assertNotIn('gifted@example.com', forwarded.as_string())

    def test_reply_to_later_forwarded_message_is_accepted(self):
        santa, recipient = self.invite()
        sent = []
        route_message(self.incoming(santa, 'giver@example.com'), self.store, self.account, sent.append)
        self.assertEqual(route_message(self.incoming(sent[0], 'gifted@example.com'), self.store, self.account, sent.append), 'forwarded')
        self.assertEqual(sent[1]['To'], 'giver@example.com')

    def test_new_email_or_wrong_thread_or_sender_is_rejected(self):
        santa, recipient = self.invite()
        send = Mock()
        fresh = self.incoming(santa, 'giver@example.com')
        del fresh['In-Reply-To']
        del fresh['References']
        wrong_thread = self.incoming(recipient, 'gifted@example.com')
        wrong_thread.replace_header('References', santa['Message-ID'])
        wrong_thread.replace_header('In-Reply-To', santa['Message-ID'])
        wrong_sender = self.incoming(santa, 'stranger@example.com')
        wrong_alias = self.incoming(santa, 'giver@example.com')
        wrong_alias.replace_header('To', alias(self.account, '0' * 32, 'santa'))
        for message in (fresh, wrong_thread, wrong_sender, wrong_alias):
            self.assertEqual(route_message(message, self.store, self.account, send), 'ignored')
        send.assert_not_called()

    def test_forged_or_unauthenticated_from_is_rejected(self):
        santa, _ = self.invite()
        send = Mock()
        forged = self.incoming(santa, 'giver@example.com')
        forged.replace_header('Authentication-Results',
                              'mx.google.com; dmarc=fail header.from=example.com')
        missing = self.incoming(santa, 'giver@example.com')
        del missing['Authentication-Results']
        mismatched = self.incoming(santa, 'giver@example.com')
        mismatched.replace_header('Authentication-Results',
                                  'mx.google.com; dmarc=pass header.from=attacker.com')
        conflicting = self.incoming(santa, 'giver@example.com')
        conflicting.replace_header('Authentication-Results',
                                   'mx.google.com; dmarc=fail header.from=example.com; dmarc=pass header.from=example.com')
        for message in (forged, missing, mismatched, conflicting):
            self.assertEqual(route_message(message, self.store, self.account, send), 'ignored')
        send.assert_not_called()

    def test_valid_ancestor_cannot_override_unrelated_immediate_parent(self):
        santa, _ = self.invite()
        message = self.incoming(santa, 'giver@example.com')
        message.replace_header('In-Reply-To', '<unrelated@example.com>')
        self.assertEqual(route_message(message, self.store, self.account, Mock()), 'ignored')

    def test_cc_automated_and_attachment_mail_is_rejected(self):
        santa, _ = self.invite()
        send = Mock()
        cc = self.incoming(santa, 'giver@example.com')
        cc['Cc'] = 'third@example.com'
        automated = self.incoming(santa, 'giver@example.com')
        automated['Auto-Submitted'] = 'auto-replied'
        attachment = self.incoming(santa, 'giver@example.com')
        attachment.add_attachment(b'image', maintype='image', subtype='png', filename='image.png')
        for message in (cc, automated, attachment):
            self.assertEqual(route_message(message, self.store, self.account, send), 'ignored')
        send.assert_not_called()

    def test_invitation_retries_unsent_side_and_is_idempotent(self):
        def fail_recipient(message):
            if message['To'] == 'gifted@example.com':
                raise OSError('SMTP failure')
        with self.assertRaises(OSError):
            send_invitations(self.store, self.account, self.token, fail_recipient)
        send = Mock()
        self.assertEqual(send_invitations(self.store, self.account, self.token, send), 1)
        self.assertEqual(send.call_args.args[0]['To'], 'gifted@example.com')
        self.assertEqual(send_invitations(self.store, self.account, self.token, send), 0)

    def test_update_email_retires_threads_and_restarts_all_affected_pairs(self):
        self.store.add_pair('gifted@example.com', 'other@example.com', self.account, 'Other')
        old_santa, _ = self.invite()
        changed = self.store.update_email('gifted@example.com', 'new@example.com')
        self.assertEqual(len(changed), 2)
        self.assertEqual(len(set(changed)), 2)
        self.assertIsNone(self.store.lookup(self.token))
        self.assertEqual(route_message(self.incoming(old_santa, 'giver@example.com'), self.store, self.account, Mock()), 'ignored')
        for token in changed:
            self.assertEqual(send_invitations(self.store, self.account, token, Mock()), 2)
        with self.assertRaises(ValueError):
            self.store.update_email('missing@example.com', 'other@example.com')

    def test_update_rejects_using_relay_account_as_participant(self):
        with self.assertRaises(ValueError):
            self.store.update_email('gifted@example.com', self.account)
        self.assertIsNotNone(self.store.lookup(self.token))

    def test_email_update_waits_for_inflight_invitation(self):
        sending = threading.Event()
        release = threading.Event()
        changed = threading.Event()
        errors = []
        def slow_send(message):
            if not sending.is_set():
                sending.set()
                if not release.wait(3):
                    raise TimeoutError('test did not release SMTP')
        def invite():
            try:
                send_invitations(ProxyStore(self.path), self.account, self.token, slow_send)
            except Exception as exc:
                errors.append(exc)
        def update():
            try:
                ProxyStore(self.path).update_email('gifted@example.com', 'new@example.com')
                changed.set()
            except Exception as exc:
                errors.append(exc)
        first = threading.Thread(target=invite)
        second = threading.Thread(target=update)
        first.start()
        try:
            self.assertTrue(sending.wait(3))
            second.start()
            self.assertFalse(changed.wait(0.2), 'update overtook an in-flight send')
        finally:
            release.set()
            first.join(3)
            if second.ident:
                second.join(3)
        self.assertEqual(errors, [])
        self.assertTrue(changed.is_set())
        self.assertIsNone(self.store.lookup(self.token))

    def test_concurrent_invites_do_not_send_duplicate_initial_messages(self):
        sending = threading.Event()
        release = threading.Event()
        second_done = threading.Event()
        messages = []
        errors = []
        def slow_send(message):
            messages.append(message)
            if not sending.is_set():
                sending.set()
                if not release.wait(3):
                    raise TimeoutError('test did not release SMTP')
        def first():
            try:
                send_invitations(ProxyStore(self.path), self.account, self.token, slow_send)
            except Exception as exc:
                errors.append(exc)
        def second():
            try:
                send_invitations(ProxyStore(self.path), self.account, self.token, slow_send)
            except Exception as exc:
                errors.append(exc)
            second_done.set()
        a = threading.Thread(target=first)
        b = threading.Thread(target=second)
        a.start()
        try:
            self.assertTrue(sending.wait(3))
            b.start()
            self.assertFalse(second_done.wait(0.2))
        finally:
            release.set()
            a.join(3)
            if b.ident:
                b.join(3)
        self.assertEqual(errors, [])
        self.assertEqual(len(messages), 2)

    def test_pair_registration_is_idempotent_across_restart(self):
        self.assertEqual(ProxyStore(self.path).add_pair('GIVER@example.com', 'gifted@example.com', self.account, 'Gifted'), self.token)

    def test_concurrent_pollers_cannot_forward_same_uid_twice(self):
        santa, _ = self.invite()
        raw = self.incoming(santa, 'giver@example.com').as_bytes()
        sending = threading.Event()
        release = threading.Event()
        fetched_twice = threading.Event()
        fetches = []
        sent = []
        errors = []
        class FakeIMAP:
            def __init__(self, *args, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def login(self, *args): return 'OK', []
            def select(self, *args): return 'OK', []
            def response(self, *args): return 'UIDVALIDITY', [b'123']
            def logout(self): pass
            def uid(self, command, *args):
                if command == 'SEARCH': return 'OK', [b'42']
                if command == 'FETCH':
                    fetches.append(1)
                    if len(fetches) == 2:
                        fetched_twice.set()
                    return 'OK', [(b'42 BODY[]', raw), b')']
                if command == 'STORE': return 'OK', []
                raise AssertionError(command)
        def slow_send(message):
            sent.append(message)
            if len(sent) == 1:
                sending.set()
                if not release.wait(3):
                    raise TimeoutError('test did not release SMTP')
        def work():
            try:
                poll_once(ProxyStore(self.path), self.account, 'fake', slow_send, FakeIMAP)
            except Exception as exc:
                errors.append(exc)
        a = threading.Thread(target=work)
        b = threading.Thread(target=work)
        a.start()
        try:
            self.assertTrue(sending.wait(3))
            b.start()
            self.assertTrue(fetched_twice.wait(3))
        finally:
            release.set()
            a.join(3)
            if b.ident:
                b.join(3)
        self.assertEqual(errors, [])
        self.assertEqual(len(sent), 1)

    def test_poll_only_marks_after_success_and_deduplicates_restart(self):
        santa, _ = self.invite()
        message = self.incoming(santa, 'giver@example.com').as_bytes()
        imaps = []
        class FakeIMAP:
            def __init__(self, *args, **kwargs):
                self.stores = []
                imaps.append(self)
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def login(self, *args): return 'OK', []
            def select(self, *args): return 'OK', []
            def response(self, *args): return 'UIDVALIDITY', [b'123']
            def logout(self): pass
            def uid(self, command, *args):
                if command == 'SEARCH': return 'OK', [b'42']
                if command == 'FETCH': return 'OK', [(b'42 BODY[]', message), b')']
                if command == 'STORE':
                    self.stores.append(args)
                    return 'OK', []
                raise AssertionError(command)
        send = Mock(side_effect=OSError('Temporary SMTP outage'))
        with self.assertLogs('secret_santa.proxy', level='ERROR'):
            poll_once(self.store, self.account, 'fake', send, FakeIMAP)
        self.assertFalse(self.store.processed('123', '42'))
        self.assertEqual(imaps[-1].stores, [])
        send.side_effect = None
        poll_once(self.store, self.account, 'fake', send, FakeIMAP)
        self.assertTrue(self.store.processed('123', '42'))
        self.assertEqual(len(imaps[-1].stores), 1)
        poll_once(ProxyStore(self.path), self.account, 'fake', send, FakeIMAP)
        self.assertEqual(send.call_count, 2)


if __name__ == '__main__':
    unittest.main()
