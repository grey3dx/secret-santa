"""Legacy entry point disabled until the draw is integrated with the Gmail proxy.

Use email_proxy.py add-pair/invite instead. The old SendGrid path exposed the API
key in logs and sent recipient contact details through a separate mail system.
"""


def fire_emails(_pairs):
    raise RuntimeError('Legacy bulk mail is disabled; use email_proxy.py add-pair and invite')
