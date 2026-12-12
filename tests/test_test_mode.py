import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from email.message import EmailMessage
from unittest.mock import Mock, patch

from email_proxy import ProxyStore, draw_test_pairs, main, parse_test_emails, route_message, send_test_invitations


class TestModeTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.db = self.root / 'test.sqlite3'
        self.account = 'test.santa.bot@gmail.com'
        self.addresses = ['elf1@example.com', 'elf2@example.com',
                          'elf3@example.com', 'elf4@example.com']

    def test_list_rejects_bad_or_duplicate_addresses_and_too_few_participants(self):
        self.assertEqual(parse_test_emails('\n# only test accounts\nELF1@example.com\n'
                                           'elf2@example.com\nelf3@example.com\n'),
                         self.addresses[:3])
        for text in ('elf1@example.com\nelf1@example.com\nelf3@example.com',
                     'elf1@example.com\ninvalid-address\nelf3@example.com',
                     'elf1@example.com\nelf2@example.com'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_test_emails(text)

    def test_legacy_shuffle_uses_each_address_once_without_self_or_reciprocal(self):
        for _ in range(12):
            draw = draw_test_pairs(self.addresses)
            self.assertEqual(set(draw), set(self.addresses))
            self.assertEqual(set(draw.values()), set(self.addresses))
            for giver, recipient in draw.items():
                self.assertNotEqual(giver, recipient)
                self.assertNotEqual(draw[recipient], giver)

    def test_cli_registers_only_file_addresses_in_new_test_database(self):
        input_file = self.root / 'participants.test-emails.txt'
        input_file.write_text('\n'.join(self.addresses), encoding='utf-8')
        env = dict(os.environ, GMAIL_ADDRESS=self.account)
        env.pop('GMAIL_APP_PASSWORD', None)
        command = [sys.executable, 'email_proxy.py', '--db', str(self.db),
                   'test-draw', '--input', str(input_file)]
        result = subprocess.run(command, cwd=Path(__file__).resolve().parents[1],
                                env=env, text=True, capture_output=True, check=True)
        self.assertIn('4 test pairs', result.stdout)
        store = ProxyStore(self.db)
        self.assertEqual(set(store.test_addresses()), set(self.addresses))
        self.assertEqual(len(store.pending_tokens()), 4)
        self.assertEqual(store.db.execute('SELECT count(*) FROM invitations').fetchone()[0], 0)
        for token in store.pending_tokens():
            giver, recipient, _, _, _ = store.lookup(token)
            self.assertIn(giver, self.addresses)
            self.assertIn(recipient, self.addresses)
        again = subprocess.run(command, cwd=Path(__file__).resolve().parents[1],
                               env=env, text=True, capture_output=True)
        self.assertNotEqual(again.returncode, 0)
        self.assertEqual(len(store.pending_tokens()), 4)

    def test_cli_test_send_requires_confirm_and_blocks_direct_invite(self):
        store = ProxyStore(self.db)
        store.add_test_draw(self.addresses, self.account, draw_test_pairs(self.addresses))
        for command in (['test-send'], ['invite', '--token', store.pending_tokens()[0]]):
            argv = ['email_proxy.py', '--db', str(self.db), *command]
            with (patch.object(sys, 'argv', argv),
                  patch.dict(os.environ, GMAIL_ADDRESS=self.account,
                             GMAIL_APP_PASSWORD='not-a-real-password'),
                  patch('email_proxy.smtp_send', side_effect=AssertionError('SMTP must not run'))):
                with self.assertRaises(SystemExit):
                    main()
        self.assertEqual(store.db.execute('SELECT count(*) FROM invitations').fetchone()[0], 0)

    def test_relay_rejects_out_of_allowlist_target_even_if_pair_corrupted(self):
        store = ProxyStore(self.db)
        store.add_test_draw(self.addresses, self.account, draw_test_pairs(self.addresses))
        sent = []
        send_test_invitations(store, self.account, sent.append)
        santa = sent[0]
        token = store.db.execute('SELECT token FROM outgoing WHERE message_id=?',
                                 (santa['Message-ID'],)).fetchone()[0]
        with store.db:
            store.db.execute('UPDATE pairs SET recipient=? WHERE token=?',
                             ('outsider@example.com', token))
        incoming = EmailMessage()
        incoming['From'] = santa['To']
        incoming['To'] = santa['Reply-To']
        incoming['In-Reply-To'] = santa['Message-ID']
        incoming['Authentication-Results'] = 'mx.google.com; dmarc=pass header.from=example.com'
        incoming.set_content('Any gift ideas?')
        outbound = Mock()
        self.assertEqual(route_message(incoming, store, self.account, outbound), 'ignored')
        outbound.assert_not_called()

    def test_test_draw_cannot_be_manually_modified(self):
        store = ProxyStore(self.db)
        store.add_test_draw(self.addresses, self.account, draw_test_pairs(self.addresses))
        with self.assertRaises(ValueError):
            store.add_pair(self.addresses[0], self.addresses[1], self.account, 'Changed')
        with self.assertRaises(ValueError):
            store.update_email(self.addresses[0], self.addresses[1])
        self.assertEqual(len(store.pending_tokens()), 4)

    def test_test_sends_are_limited_to_allowlist_and_resume_without_duplicates(self):
        store = ProxyStore(self.db)
        draw = draw_test_pairs(self.addresses)
        store.add_test_draw(self.addresses, self.account, draw)
        sent = []
        self.assertEqual(send_test_invitations(store, self.account, sent.append), 8)
        self.assertEqual({message['To'] for message in sent}, set(self.addresses))
        self.assertEqual(send_test_invitations(store, self.account, sent.append), 0)
        with self.assertRaises(ValueError):
            store.add_pair('outsider@example.com', self.addresses[0], self.account, 'Elf')
        with self.assertRaises(ValueError):
            store.update_email(self.addresses[0], 'outsider@example.com')


if __name__ == '__main__':
    unittest.main()
