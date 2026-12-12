import json
import os
import sqlite3
import smtplib
import subprocess
import sys
import tempfile
import threading
import unittest
from email import policy
from email.parser import BytesParser
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock, patch

from email_proxy import (ProxyStore, alias, route_message, send_invitations, poll_once,
                         resume_pending, reconcile_uncertain, DeliveryUncertain, smtp_send, main)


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

    def test_preview_command_writes_private_messages_without_inviting_or_gmail(self):
        output = Path(self.directory.name) / 'preview'
        env = dict(os.environ, GMAIL_ADDRESS=self.account)
        env.pop('GMAIL_APP_PASSWORD', None)
        subprocess.run([sys.executable, 'email_proxy.py', '--db', str(self.path),
                        'preview', '--token', self.token, '--out', str(output)],
                       cwd=Path(__file__).resolve().parents[1], env=env,
                       capture_output=True, text=True, check=True)
        self.assertIsNone(self.store.invitation(self.token, 'santa'))
        self.assertIsNone(self.store.invitation(self.token, 'recipient'))
        from stat import S_IMODE
        self.assertEqual(S_IMODE(output.stat().st_mode), 0o700)
        self.assertEqual(sorted(path.name for path in output.iterdir()),
                         ['recipient.eml', 'santa.eml'])
        for path in output.iterdir():
            self.assertEqual(S_IMODE(path.stat().st_mode), 0o600)
        santa = BytesParser(policy=policy.default).parsebytes((output / 'santa.eml').read_bytes())
        recipient = BytesParser(policy=policy.default).parsebytes((output / 'recipient.eml').read_bytes())
        self.assertIn('$40 to $60', santa.get_body(preferencelist=('plain',)).get_content())
        self.assertNotIn('giver@example.com', recipient.as_string())
        self.assertIsNone(santa['Reply-To'])
        self.assertIsNone(recipient['Reply-To'])

    def test_add_pair_cli_reads_form_row_from_stdin_without_sending(self):
        row = {'Email Address': 'form-collector@example.com', 'email id': 'new@example.com',
               'Full Name': 'New Recipient', 'Address Line 1': '1 Pine Road',
               'Additional Notes (Gift ideas, availability to receive etc)': 'Book ideas'}
        env = dict(os.environ, GMAIL_ADDRESS=self.account)
        result = subprocess.run(
            [sys.executable, 'email_proxy.py', '--db', str(self.path), 'add-pair',
             '--santa', 'someone@example.com', '--form-row', '-'],
            input=json.dumps(row), text=True, capture_output=True, env=env,
            cwd=Path(__file__).resolve().parents[1], check=True)
        pair = self.store.lookup(result.stdout.strip())
        self.assertEqual(pair[:3], ('someone@example.com', 'new@example.com', 'New Recipient'))
        self.assertEqual(json.loads(pair[4])['address_line_1'], '1 Pine Road')
        self.assertNotIn('form-collector@example.com', json.dumps(pair))
        self.assertEqual(self.store.invitation(result.stdout.strip(), 'santa'), None)

    def test_assignment_uses_form_details_only_for_santa(self):
        from email_proxy import recipient_from_form_row
        row = {'Email Address': 'form-owner@example.com', 'email id': 'gifted@example.com',
               'Full Name': 'Gifted & Co <script>', 'Address Line 1': '12 Evergreen St',
               'Address Line 2': 'Flat 2', 'City': 'Pine Town', 'State': 'CA',
               'Country': 'USA', 'Zip Code': '01234', 'Phone Number': '+1 555 0100',
               'Additional Notes (Gift ideas, availability to receive etc)': 'Loves tea & books\nHome after 5'}
        email, name, profile = recipient_from_form_row(row)
        self.assertEqual(email, 'gifted@example.com')
        self.assertEqual(name, row['Full Name'])
        token = self.store.add_pair('giver2@example.com', email, self.account, name, profile)
        sent = []
        send_invitations(self.store, self.account, token, sent.append)
        santa, recipient = sent
        plain = santa.get_body(preferencelist=('plain',)).get_content()
        rich = santa.get_body(preferencelist=('html',)).get_content()
        for value in ('12 Evergreen St', 'Flat 2', 'Pine Town', 'CA', 'USA', '01234',
                      '+1 555 0100', 'Home after 5'):
            self.assertIn(value, plain)
            self.assertIn(value, rich)
            self.assertNotIn(value, recipient.as_string())
        self.assertIn('Loves tea & books', plain)
        self.assertIn('Loves tea &amp; books', rich)
        self.assertIn('Gifted &amp; Co &lt;script&gt;', rich)
        self.assertIn('🎅 Secret Santa 🎁', rich)
        self.assertIn('thought that counts', rich)
        for text in ('$40 to $60', 'send your gift', 'naughty list', 'Happy New Year'):
            self.assertIn(text, rich)
            self.assertIn(text, plain)
        self.assertNotIn('<strong>Email:</strong>', rich)
        self.assertNotIn('gifted@example.com', santa.as_string())
        self.assertNotIn('form-owner@example.com', santa.as_string() + recipient.as_string())

    def test_assignment_without_profile_omits_shipping_section(self):
        santa, recipient = self.invite()
        for message in (santa, recipient):
            self.assertNotIn('Mailing address', message.as_string())
            self.assertNotIn('Phone number', message.as_string())

    def test_form_row_requires_manually_entered_email_id(self):
        from email_proxy import recipient_from_form_row
        with self.assertRaises(ValueError):
            recipient_from_form_row({'Email Address': 'form-owner@example.com',
                                     'Full Name': 'Someone'})

    def test_form_row_accepts_blank_optional_fields(self):
        from email_proxy import recipient_from_form_row
        email, name, profile = recipient_from_form_row({
            'email id': 'gifted@example.com', 'Full Name': 'Gifted',
            'Address Line 2': None, 'Phone Number': '', 'Zip Code': '00701'})
        self.assertEqual((email, name), ('gifted@example.com', 'Gifted'))
        self.assertEqual(profile, {'zip_code': '00701'})

    def test_queued_invitation_prevents_stale_profile_enrichment(self):
        token = self.store.add_pair('giver2@example.com', 'winter@example.com',
                                    self.account, 'Winter')
        with self.assertRaises(OSError):
            send_invitations(self.store, self.account, token,
                             Mock(side_effect=OSError('SMTP login failed')))
        with self.assertRaises(ValueError):
            self.store.add_pair('giver2@example.com', 'winter@example.com',
                                self.account, 'Winter', {'notes': 'New gift notes'})

    def test_uninvited_pair_can_be_enriched_without_changing_token(self):
        token = self.store.add_pair('giver2@example.com', 'winter@example.com',
                                    self.account, 'Winter')
        same = self.store.add_pair('giver2@example.com', 'winter@example.com',
                                   self.account, 'Winter', {'notes': 'Tea and scarves'})
        self.assertEqual(same, token)
        self.assertEqual(json.loads(self.store.lookup(token)[4]), {'notes': 'Tea and scarves'})
        sent = []
        send_invitations(self.store, self.account, token, sent.append)
        self.assertIn('Tea and scarves', sent[0].get_body(preferencelist=('plain',)).get_content())
        self.assertEqual(self.store.add_pair('giver2@example.com', 'winter@example.com',
                                             self.account, 'Winter'), token)
        with self.assertRaises(ValueError):
            self.store.add_pair('giver2@example.com', 'winter@example.com',
                                self.account, 'Winter', {'notes': 'Changed after send'})

    def test_email_correction_keeps_giftee_details_for_new_invitation(self):
        token = self.store.add_pair('giver2@example.com', 'winter@example.com',
                                    self.account, 'Winter', {'phone_number': '+1 555 0123',
                                                            'notes': 'Tea and scarves'})
        replacement = self.store.update_email('winter@example.com', 'winter-new@example.com')
        self.assertEqual(len(replacement), 1)
        self.assertIsNone(self.store.lookup(token))
        sent = []
        send_invitations(self.store, self.account, replacement[0], sent.append)
        self.assertEqual(sent[0]['To'], 'giver2@example.com')
        self.assertIn('Tea and scarves', sent[0].get_body(preferencelist=('plain',)).get_content())
        self.assertIn('+1 555 0123', sent[0].get_body(preferencelist=('html',)).get_content())
        self.assertNotIn('+1 555 0123', sent[1].as_string())

    def test_old_pair_database_migrates_without_losing_pair(self):
        old_path = Path(self.directory.name) / 'old.sqlite3'
        with sqlite3.connect(old_path) as db:
            db.execute('CREATE TABLE pairs (token TEXT PRIMARY KEY, santa TEXT NOT NULL, '
                       'recipient TEXT NOT NULL, recipient_name TEXT NOT NULL, '
                       'account TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)')
            db.execute('INSERT INTO pairs VALUES (?, ?, ?, ?, ?, 1)',
                       ('a' * 32, 'old-giver@example.com', 'old-gifted@example.com',
                        'Old Gifted', self.account))
        migrated = ProxyStore(old_path)
        self.assertEqual(migrated.lookup('a' * 32)[:3],
                         ('old-giver@example.com', 'old-gifted@example.com', 'Old Gifted'))
        self.assertEqual(json.loads(migrated.lookup('a' * 32)[4]), {})
        self.assertEqual(migrated.add_pair('old-giver@example.com', 'old-gifted@example.com',
                                           self.account, 'Old Gifted', {'notes': 'Warm socks'}),
                         'a' * 32)
        sent = []
        send_invitations(migrated, self.account, 'a' * 32, sent.append)
        self.assertIn('Warm socks', sent[0].get_body(preferencelist=('plain',)).get_content())
        self.assertEqual(len(sent), 2)

    def test_pair_profile_data_file_is_private(self):
        from stat import S_IMODE
        self.assertEqual(S_IMODE(self.path.stat().st_mode), 0o600)

    def test_two_invitations_have_distinct_threads_and_assignment_names_santee(self):
        santa, recipient = self.invite()
        self.assertNotEqual(santa['Reply-To'], recipient['Reply-To'])
        self.assertNotEqual(santa['Message-ID'], recipient['Message-ID'])
        self.assertIn('assignment', santa['Subject'].lower())
        self.assertIn('Gifted', santa.get_body(preferencelist=('plain',)).get_content())
        self.assertNotIn('gifted@example.com', santa.get_body(preferencelist=('plain',)).get_content())
        self.assertIn('reply', recipient.get_body(preferencelist=('plain',)).get_content().lower())
        self.assertNotIn('giver@example.com', recipient.as_string())

    def test_invitations_include_escaped_festive_html_and_plain_text(self):
        token = self.store.add_pair('another@example.com', 'winter@example.com',
                                    self.account, '<Snow & Co>')
        messages = []
        send_invitations(self.store, self.account, token, messages.append)
        santa, recipient = messages
        for message in messages:
            self.assertEqual(message.get_content_type(), 'multipart/alternative')
            self.assertIn('Secret Santa', message.get_body(preferencelist=('html',)).get_content())
            self.assertTrue(message.get_body(preferencelist=('plain',)).get_content())
            self.assertIn('quoted', message.get_body(preferencelist=('html',)).get_content().lower())
            self.assertIn('quoted', message.get_body(preferencelist=('plain',)).get_content().lower())
        html = santa.get_body(preferencelist=('html',)).get_content()
        self.assertIn('&lt;Snow &amp; Co&gt;', html)
        self.assertNotIn('<Snow & Co>', html)
        self.assertIn('<Snow & Co>', santa.get_body(preferencelist=('plain',)).get_content())
        self.assertNotIn('another@example.com', recipient.as_string())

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
        self.assertIn('What would you like?', forwarded.get_body(preferencelist=('plain',)).get_content())
        self.assertNotIn('giver@example.com', forwarded.as_string())

    def test_relay_extracts_text_into_festive_template_without_injecting_html(self):
        santa, recipient = self.invite()
        message = self.incoming(santa, 'giver@example.com',
                                'Tea & <script>alert(1)</script>\nAnd cocoa')
        sent = []
        self.assertEqual(route_message(message, self.store, self.account, sent.append), 'forwarded')
        outgoing = sent[0]
        self.assertEqual(outgoing.get_content_type(), 'multipart/alternative')
        plain = outgoing.get_body(preferencelist=('plain',)).get_content()
        rich = outgoing.get_body(preferencelist=('html',)).get_content()
        self.assertIn('Tea & <script>alert(1)</script>', plain)
        self.assertIn('Tea &amp; &lt;script&gt;alert(1)&lt;/script&gt;', rich)
        self.assertNotIn('<script>alert(1)</script>', rich)
        self.assertIn('<br>', rich)
        self.assertIn('Secret Santa', rich)
        self.assertIn('quoted', plain.lower())
        self.assertIn('quoted', rich.lower())
        self.assertEqual(outgoing['In-Reply-To'], recipient['Message-ID'])

    def test_multipart_reply_uses_plain_part_not_hidden_html(self):
        santa, _ = self.invite()
        incoming = self.incoming(santa, 'giver@example.com', 'Visible gift hint')
        incoming.add_alternative('<style>.hide{display:none}</style>'
                                 '<span class="hide">private note</span><p>Visible gift hint</p>',
                                 subtype='html')
        sent = []
        self.assertEqual(route_message(incoming, self.store, self.account, sent.append), 'forwarded')
        plain = sent[0].get_body(preferencelist=('plain',)).get_content()
        self.assertIn('Visible gift hint', plain)
        self.assertNotIn('private note', sent[0].as_string())

    def test_filename_free_inline_rfc822_part_is_not_relayed(self):
        santa, _ = self.invite()
        incoming = self.incoming(santa, 'giver@example.com')
        incoming.clear_content()
        nested = EmailMessage()
        nested.set_content('private attachment text')
        part = EmailMessage()
        part.set_type('message/rfc822')
        part.set_payload([nested])
        incoming.make_mixed()
        incoming.attach(part)
        send = Mock()
        self.assertEqual(route_message(incoming, self.store, self.account, send), 'ignored')
        send.assert_not_called()

    def test_html_only_with_stylesheet_is_not_forwarded(self):
        santa, _ = self.invite()
        incoming = self.incoming(santa, 'giver@example.com')
        incoming.set_content('<style>.hide{display:none}</style>'
                             '<span class="hide">private text</span><p>Visible hint</p>',
                             subtype='html')
        sent = Mock()
        self.assertEqual(route_message(incoming, self.store, self.account, sent), 'ignored')
        sent.assert_not_called()

    def test_malformed_html_only_reply_is_not_partially_forwarded(self):
        santa, _ = self.invite()
        incoming = self.incoming(santa, 'giver@example.com')
        incoming.set_content('<p>Visible hint</p><div><span style="display:none">secret</div>'
                             '<div>visible after</div>', subtype='html')
        sent = Mock()
        self.assertEqual(route_message(incoming, self.store, self.account, sent), 'ignored')
        sent.assert_not_called()

    def test_html_only_reply_is_not_forwarded(self):
        santa, _ = self.invite()
        incoming = self.incoming(santa, 'giver@example.com')
        incoming.set_content('<p>Tea &amp; cocoa<br>Friday?</p><script>steal()</script>', subtype='html')
        sent = Mock()
        self.assertEqual(route_message(incoming, self.store, self.account, sent), 'ignored')
        sent.assert_not_called()

    def test_malformed_hidden_html_tags_are_not_forwarded(self):
        santa, _ = self.invite()
        incoming = self.incoming(santa, 'giver@example.com')
        incoming.set_content('<p>Visible hint</p><template>before</style>after</template>', subtype='html')
        sent = Mock()
        self.assertEqual(route_message(incoming, self.store, self.account, sent), 'ignored')
        sent.assert_not_called()

    def test_inline_filename_part_is_not_forwarded(self):
        santa, _ = self.invite()
        incoming = self.incoming(santa, 'giver@example.com')
        inline = EmailMessage()
        inline.set_content('<p>Extra note</p>', subtype='html')
        inline.add_header('Content-Disposition', 'inline', filename='note.html')
        incoming.make_mixed()
        incoming.attach(inline)
        sent = Mock()
        self.assertEqual(route_message(incoming, self.store, self.account, sent), 'ignored')
        sent.assert_not_called()

    def test_html_reply_with_css_hidden_text_is_not_forwarded(self):
        santa, _ = self.invite()
        incoming = self.incoming(santa, 'giver@example.com')
        incoming.set_content('<div style="display:none"><div>do not relay</div>still hidden</div>'
                             '<p>Warm socks</p>', subtype='html')
        sent = Mock()
        self.assertEqual(route_message(incoming, self.store, self.account, sent), 'ignored')
        sent.assert_not_called()

    def test_rendered_message_over_size_limit_is_ignored(self):
        santa, _ = self.invite()
        incoming = self.incoming(santa, 'giver@example.com', '&' * 99000)
        sent = Mock()
        self.assertEqual(route_message(incoming, self.store, self.account, sent), 'ignored')
        sent.assert_not_called()

    def test_blank_plain_part_does_not_fall_back_to_html(self):
        santa, _ = self.invite()
        incoming = self.incoming(santa, 'giver@example.com')
        incoming.set_content('   ')
        incoming.add_alternative('<p>Hot cocoa &amp; cookies</p>', subtype='html')
        sent = Mock()
        self.assertEqual(route_message(incoming, self.store, self.account, sent), 'ignored')
        sent.assert_not_called()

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

    def test_outbox_status_and_manual_uncertain_retry_require_acknowledgment(self):
        delivered = []
        def crash(message):
            delivered.append(message)
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            send_invitations(self.store, self.account, self.token, crash)
        resume_pending(ProxyStore(self.path), self.account, Mock())
        message_id = delivered[0]['Message-ID']
        argv = ['email_proxy.py', '--db', str(self.path), 'outbox-status']
        with (patch.object(sys, 'argv', argv),
              patch.dict(os.environ, GMAIL_ADDRESS=self.account)):
            with patch('sys.stdout', new_callable=__import__('io').StringIO) as output:
                main()
            self.assertIn('uncertain', output.getvalue())
            self.assertIn(message_id, output.getvalue())
            sys.argv[:] = ['email_proxy.py', '--db', str(self.path),
                           'resolve-uncertain', '--message-id', message_id, '--retry']
            with self.assertRaises(SystemExit):
                main()
            self.assertEqual(self.store.db.execute(
                'SELECT status FROM outbox WHERE message_id=?', (message_id,)).fetchone()[0], 'uncertain')
            sys.argv.append('--confirm-duplicate-risk')
            main()
        self.assertEqual(self.store.db.execute(
            'SELECT status FROM outbox WHERE message_id=?', (message_id,)).fetchone()[0], 'pending')

    def test_resume_all_requires_confirmation_and_starts_every_production_pair(self):
        second = self.store.add_pair('other@example.com', 'winter@example.com',
                                     self.account, 'Winter')
        sent = []
        argv = ['email_proxy.py', '--db', str(self.path), 'resume-all']
        with (patch.object(sys, 'argv', argv),
              patch.dict(os.environ, GMAIL_ADDRESS=self.account, GMAIL_APP_PASSWORD='fake'),
              patch('email_proxy.smtp_send', side_effect=lambda account, password, message: sent.append(message))):
            with self.assertRaises(SystemExit):
                main()
            self.assertEqual(sent, [])
            sys.argv.append('--confirm-send')
            main()
        self.assertEqual(len(sent), 4)
        self.assertEqual(self.store.pending_tokens(), [])
        self.assertEqual(len({message['Message-ID'] for message in sent}), 4)

    def test_serve_reconciles_and_drains_queued_mail_before_polling(self):
        argv = ['email_proxy.py', '--db', str(self.path), 'serve']
        with (patch.object(sys, 'argv', argv),
              patch.dict(os.environ, GMAIL_ADDRESS=self.account, GMAIL_APP_PASSWORD='fake'),
              patch('email_proxy.reconcile_uncertain') as reconcile,
              patch('email_proxy.resume_pending') as resume,
              patch('email_proxy.poll_once') as poll,
              patch('email_proxy.time.sleep', side_effect=KeyboardInterrupt)):
            with self.assertRaises(KeyboardInterrupt):
                main()
        self.assertEqual(reconcile.call_count, 1)
        self.assertEqual(resume.call_count, 1)
        self.assertEqual(poll.call_count, 1)

    def test_smtp_data_error_is_uncertain_but_login_error_is_retryable(self):
        message = EmailMessage()
        message['From'] = self.account
        message['To'] = 'giver@example.com'
        message.set_content('Hello')
        with patch('email_proxy.smtplib.SMTP_SSL') as connection:
            smtp = connection.return_value.__enter__.return_value
            smtp.send_message.side_effect = OSError('lost connection after DATA')
            with self.assertRaises(DeliveryUncertain):
                smtp_send(self.account, 'fake', message)
            smtp.send_message.side_effect = None
            smtp.login.side_effect = OSError('could not log in')
            with self.assertRaises(OSError):
                smtp_send(self.account, 'fake', message)

    def test_all_recipients_refused_before_data_is_retryable(self):
        message = EmailMessage()
        message['From'] = self.account
        message['To'] = 'giver@example.com'
        message.set_content('Hello')
        refusal = smtplib.SMTPRecipientsRefused({'giver@example.com': (450, b'temporary refusal')})
        with patch('email_proxy.smtplib.SMTP_SSL') as connection:
            connection.return_value.__enter__.return_value.send_message.side_effect = refusal
            with self.assertRaises(smtplib.SMTPRecipientsRefused):
                smtp_send(self.account, 'fake', message)

    def test_smtp_disconnect_after_data_is_uncertain(self):
        message = EmailMessage()
        message['From'] = self.account
        message['To'] = 'giver@example.com'
        message.set_content('Hello')
        with patch('email_proxy.smtplib.SMTP_SSL') as connection:
            connection.return_value.__enter__.return_value.send_message.return_value = {}
            connection.return_value.__exit__.side_effect = OSError('QUIT failed after DATA')
            with self.assertRaises(DeliveryUncertain):
                smtp_send(self.account, 'fake', message)

    def test_smtp_recipient_refusal_is_not_marked_delivered(self):
        message = EmailMessage()
        message['From'] = self.account
        message['To'] = 'giver@example.com'
        message.set_content('Hello')
        with patch('email_proxy.smtplib.SMTP_SSL') as connection:
            connection.return_value.__enter__.return_value.send_message.return_value = {
                'giver@example.com': (550, b'not accepted')}
            with self.assertRaises(OSError):
                smtp_send(self.account, 'fake', message)

    def test_resume_recovers_prepared_legacy_invitation_without_outbox(self):
        self.store.prepare_invitation(self.token, 'santa')
        restarted = ProxyStore(self.path)
        sent = []
        self.assertEqual(resume_pending(restarted, self.account, sent.append), 2)
        self.assertEqual({message['To'] for message in sent},
                         {'giver@example.com', 'gifted@example.com'})
        self.assertEqual(restarted.pending_tokens(), [])

    def test_crash_after_smtp_acceptance_leaves_uncertain_message_not_auto_resent(self):
        accepted = []
        def crash(message):
            accepted.append(message)
            raise KeyboardInterrupt('process killed after SMTP acceptance')
        with self.assertRaises(KeyboardInterrupt):
            send_invitations(self.store, self.account, self.token, crash)
        restarted = ProxyStore(self.path)
        sender = Mock()
        self.assertEqual(resume_pending(restarted, self.account, sender), 1)
        self.assertEqual(sender.call_count, 1)
        self.assertEqual(sender.call_args.args[0]['To'], 'gifted@example.com')
        self.assertEqual(len(accepted), 1)
        self.assertEqual(restarted.db.execute("SELECT count(*) FROM outbox WHERE status='uncertain'").fetchone()[0], 1)
        self.assertEqual(restarted.db.execute("SELECT count(*) FROM outbox WHERE status='sent'").fetchone()[0], 1)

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

    def test_sent_mail_reconciliation_checks_exact_id_and_recipient(self):
        delivered = []
        def crash(message):
            delivered.append(message)
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            send_invitations(self.store, self.account, self.token, crash)
        message = delivered[0]
        class SentIMAP:
            wrong = True
            def __init__(self, *args, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def login(self, *args): return 'OK', []
            def logout(self): pass
            def list(self): return 'OK', [b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"']
            def select(self, mailbox, readonly=False):
                assert mailbox == '"[Gmail]/Sent Mail"', mailbox
                assert readonly
                return 'OK', [b'1']
            def uid(self, command, *args):
                if command == 'SEARCH': return 'OK', [b'88']
                if command == 'FETCH':
                    to = 'outsider@example.com' if self.wrong else message['To']
                    headers = f'Message-ID: {message["Message-ID"]}\r\nTo: {to}\r\n\r\n'.encode()
                    return 'OK', [(b'88 BODY[]', headers), b')']
                raise AssertionError(command)
        restarted = ProxyStore(self.path)
        self.assertEqual(reconcile_uncertain(restarted, self.account, 'fake', SentIMAP), 0)
        self.assertEqual(restarted.invitation(self.token, 'santa')[1], 0)
        SentIMAP.wrong = False
        self.assertEqual(reconcile_uncertain(restarted, self.account, 'fake', SentIMAP), 1)
        self.assertEqual(restarted.invitation(self.token, 'santa')[1], 1)
        self.assertEqual(reconcile_uncertain(restarted, self.account, 'fake', SentIMAP), 0)

    def test_crashed_relay_is_queued_without_duplicate_on_restart(self):
        santa, _ = self.invite()
        raw = self.incoming(santa, 'giver@example.com').as_bytes()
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
                if command == 'FETCH': return 'OK', [(b'42 BODY[]', raw), b')']
                if command == 'STORE': return 'OK', []
                raise AssertionError(command)
        accepted = []
        def crash(message):
            accepted.append(message)
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            poll_once(self.store, self.account, 'fake', crash, FakeIMAP)
        restarted = ProxyStore(self.path)
        sender = Mock()
        poll_once(restarted, self.account, 'fake', sender, FakeIMAP)
        resume_pending(restarted, self.account, sender)
        sender.assert_not_called()
        self.assertFalse(restarted.processed('123', '42'))
        self.assertEqual(len(accepted), 1)
        self.assertEqual(restarted.db.execute("SELECT count(*) FROM outbox WHERE kind='relay' AND status='uncertain'").fetchone()[0], 1)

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
                if command == 'SEARCH':
                    assert args == (None, 'ALL'), args
                    return 'OK', [b'42']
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
        self.assertEqual(self.store.db.execute("SELECT status FROM outbox WHERE kind='relay'").fetchone()[0], 'pending')
        with self.store.db:
            self.store.db.execute("UPDATE outbox SET next_attempt=0 WHERE kind='relay'")
        send.side_effect = None
        poll_once(self.store, self.account, 'fake', send, FakeIMAP)
        self.assertTrue(self.store.processed('123', '42'))
        self.assertEqual(len(imaps[-1].stores), 1)
        poll_once(ProxyStore(self.path), self.account, 'fake', send, FakeIMAP)
        self.assertEqual(send.call_count, 2)


if __name__ == '__main__':
    unittest.main()
