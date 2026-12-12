import unittest
from email_client import fire_emails


class LegacyMailTest(unittest.TestCase):
    def test_old_bulk_send_path_is_disabled(self):
        with self.assertRaisesRegex(RuntimeError, 'email_proxy.py'):
            fire_emails([])


if __name__ == '__main__':
    unittest.main()
