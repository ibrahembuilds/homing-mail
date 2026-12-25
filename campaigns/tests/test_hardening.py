"""Regressions around who may be mailed again: refusals that are about the
sender rather than the address, opt-outs that must outlive a campaign, and the
places where a slow or hostile outside server could hurt this one."""
import http.server
import json
import pathlib
import re
import sqlite3
import subprocess
import tarfile
import threading
import time

import pytest

from app import bounces, contacts, events, leadtools, security, service, writer
from tests.test_accounts import add_account
from tests.test_e2e import DSN, HTML, body_of, env, make_campaign, make_list, parsed  # noqa: F401
from tests.test_outreach import raw_reply

ROOT = pathlib.Path(__file__).resolve().parents[2]
BLOCKLISTED = '554 5.7.1 Service unavailable; Client host [203.0.113.9] blocked using zen.spamhaus.org'
DAILY_LIMIT = '550 5.4.5 Daily user sending limit exceeded. For more information on Gmail sending limits'


def start(e, **extra):
    list_id = make_list(e)
    campaign_id = make_campaign(e, list_id, **extra)
    service.schedule_campaign(e.db, e.db.settings(), campaign_id)
    return campaign_id


def message_to(e, address):
    return e.db.one("SELECT * FROM messages WHERE to_email = ? AND kind = 'campaign' ORDER BY step", address)


# -- refusals: the address, or the sender? -------------------------------------------
@pytest.mark.parametrize('status, text, expected', [
    ('5.1.1', '550 5.1.1 The email account that you tried to reach does not exist', 'hard'),
    ('5.1.10', '550 5.1.10 RESOLVER.ADR.RecipientNotFound; Recipient not found', 'hard'),
    ('5.4.1', '550 5.4.1 Recipient address rejected: Access denied. AS(201806281)', 'hard'),
    ('5.4.4', 'Host or domain name not found. Name service error for name=gone.example', 'hard'),
    ('5.7.1', '550 5.7.1 <x@example.com>: Recipient address rejected: user unknown', 'hard'),
    ('', '550 No such user here', 'hard'),
    ('', '550 x@example.com', 'hard'),
    ('5.7.1', '554 5.7.1 Service unavailable; Client host [203.0.113.9] blocked using zen.spamhaus.org', 'blocked'),
    ('5.7.26', '550 5.7.26 This mail has been blocked because the sender is unauthenticated', 'blocked'),
    ('5.7.1', '554 5.7.1 <x@example.com>: Relay access denied', 'blocked'),
    ('', '550 Message rejected: listed at bl.spamcop.net', 'blocked'),
    ('5.6.0', '550 5.6.0 Message content rejected', 'blocked'),
    ('5.1.8', '550 5.1.8 Access denied, bad outbound sender', 'blocked'),
    ('5.4.5', DAILY_LIMIT, 'limit'),
    ('5.1.90', "550 5.1.90 Your message can't be sent because you've reached your daily limit for message "
               'recipients', 'limit'),
    ('5.2.2', '552 5.2.2 The email account that you tried to reach is over quota', 'soft'),
    ('5.2.1', '550 5.2.1 The email account that you tried to reach is disabled', 'soft'),
    ('4.2.2', '452 4.2.2 The recipient is over quota', 'soft'),
    ('4.7.0', '421 4.7.0 Try again later', 'soft'),
    ('', '550 <spam@example.com>: no such user', 'hard'),
    ('', "550 5.7.1 Unfortunately, messages from [203.0.113.9] weren't sent. Please "
         'contact your Internet service provider since part of their network is on our block list (S3150).', 'blocked'),
    ('', '550 5.5.0 Requested action not taken: mailbox unavailable', 'hard'),
    ('', "554 delivery error: dd This user doesn't have a yahoo.com account (x@yahoo.com) [0]", 'hard'),
    ('', '554 5.7.9 Message not accepted for policy reasons.', 'blocked'),
    ('', '554 5.7.1 [HM08] Message rejected due to local policy.', 'blocked'),
    ('', '550 5.7.1 [203.0.113.9] Our system has detected that this message is likely unsolicited mail.', 'blocked'),
    ('5.7.25', '550 5.7.25 The IP address sending this message does not have a PTR record setup', 'blocked'),
    ('', '552 5.2.2 Mailbox size limit exceeded', 'soft'),
    ('', '552 Mailbox size limit exceeded', 'soft'),
    ('', '552 mailbox full', 'soft'),
    ('', '554 5.2.2 mailbox full; STOREDRV.Deliver.Exception:QuotaExceededException', 'soft'),
    ('', '552 5.3.4 Message size exceeds fixed limit', 'blocked'),
    ('', '550 5.1.1 <x@example.com>: Recipient address rejected: User unknown in local recipient table', 'hard'),
    ('', '550 Sender domain does not exist', 'blocked'),
    ('', '550 5.1.0 Sender rejected', 'blocked'),
    ('', '550 5.1.0 Address rejected', 'hard'),
    ('', '553 5.1.8 <a@b.example>: Sender address rejected: Domain not found', 'blocked'),
    ('', '550 Administrative prohibition - envelope blocked', 'blocked'),
    ('', '550 Invalid Recipient - https://community.mimecast.com/docs/DOC-1369#550', 'hard'),
    ('5.4.316', '550 5.4.316 Message expired, connection refused', 'soft'),
    ('5.4.310', '550 5.4.310 DNS domain gone.example does not exist', 'hard'),
    ('5.4.7', 'delivery temporarily suspended: message expired', 'soft'),
    ('5.7.509', '550 5.7.509 Access denied, sending domain example.com does not pass DMARC verification', 'blocked'),
    ('5.7.133', '550 5.7.133 RESOLVER.RST.SenderNotAuthenticatedForGroup; authentication required', 'blocked'),
    ('5.7.708', '550 5.7.708 Service unavailable. Access denied, traffic not accepted from this IP', 'blocked'),
    ('', '550 5.4.6 Unusual sending activity detected. Please try after sometime', 'limit'),
    ('', '554 5.2.0 STOREDRV.Submission.Exception:SubmissionQuotaExceededException', 'limit'),
    ('5.1.1', 'The message could not be delivered. The sender is not to blame; the user does '
         'not exist. Please notify the sender.', 'hard'),
    ('', "553 sorry, that domain isn't in my list of allowed rcpthosts (#5.7.1)", 'blocked'),
    ('', '511 5.1.1 unknown address', 'hard'),
    ('', '550 5.7.1 Recipient rejected: address not listed in directory', 'hard'),
    ('5.0.0', '550 permanent failure for one or more recipients (x@y.example:blocked)', 'blocked'),
])
def test_refusals_are_told_apart(status, text, expected):
    assert bounces.classify(status, text) == expected


def test_a_blocklisting_does_not_burn_the_lead(env):
    """The receiver refuses *us*. The person exists and must stay on the list."""
    env.catcher.refuse['carol@example.org'] = BLOCKLISTED
    start(env)
    env.drain()
    row = message_to(env, 'carol@example.org')
    assert row['status'] == 'failed' and 'spamhaus' in row['error']
    assert contacts.is_suppressed(env.db, 'carol@example.org') is None
    assert env.db.val("SELECT status FROM contacts WHERE email = 'carol@example.org'") == 'active'


def test_a_blocked_report_does_not_burn_the_lead(env):
    start(env)
    env.drain()
    mid = message_to(env, 'ana@example.com')['id']
    report = bounces.parse_report(DSN.format(mid=mid, rcpt='ana@example.com', status='5.7.1',
                                             diag=f'smtp; {BLOCKLISTED}').encode())
    assert report['kind'] == 'bounce' and report['type'] == 'blocked' and report['hard'] is False
    assert bounces.apply_report(env.db, report)
    row = message_to(env, 'ana@example.com')
    assert (row['status'], row['bounce_type']) == ('bounced', 'blocked')
    assert contacts.is_suppressed(env.db, 'ana@example.com') is None
    assert env.db.val("SELECT soft_bounces FROM contacts WHERE email = 'ana@example.com'") == 0


def test_a_campaign_stops_when_receivers_block_the_sender(env):
    campaign_id = start(env)
    env.drain()
    ts = time.time()
    env.db.run("UPDATE campaigns SET status = 'sending' WHERE id = ?", campaign_id)
    for i in range(60):
        blocked = i < 8
        env.db.run("INSERT INTO messages (id, campaign_id, kind, to_email, to_domain, status, sent_at, bounced_at, "
                   "bounce_type, step, created_at) VALUES (?, ?, 'campaign', ?, 'example.com', ?, ?, ?, ?, 0, ?)",
                   security.new_id(), campaign_id, f'x{i}@example.com', 'bounced' if blocked else 'sent', ts,
                   ts if blocked else None, 'blocked' if blocked else '', ts)
    env.db.run("INSERT INTO messages (id, campaign_id, kind, to_email, to_domain, status, step, created_at) "
               "VALUES (?, ?, 'campaign', 'next@example.com', 'example.com', 'queued', 0, ?)",
               security.new_id(), campaign_id, ts)
    env.engine.tick()
    row = service.get_campaign(env.db, campaign_id)
    assert row['status'] == 'paused' and 'blocked by the receiving servers' in row['hold_reason']


def test_an_account_over_its_daily_limit_waits_and_loses_nobody(env):
    account_id = add_account(env, 'sam@send-one.test', 'pw')
    for address in ('ana@example.com', 'bob@example.com', 'carol@example.org', 'dave@example.net'):
        env.catcher.refuse[address] = DAILY_LIMIT
    campaign_id = start(env, mailbox_ids=[account_id])
    env.drain(rounds=5)
    statuses = {r['status'] for r in env.db.q('SELECT status FROM messages WHERE campaign_id = ?', campaign_id)}
    assert statuses == {'queued'}
    assert env.db.val('SELECT COUNT(*) FROM suppressions') == 0
    account = env.db.one('SELECT * FROM mailboxes WHERE id = ?', account_id)
    assert account['retry_at'] > time.time() + 3000 and 'limit' in account['last_error']
    assert service.get_campaign(env.db, campaign_id)['status'] == 'sending'

    # Once the provider accepts mail again, everyone gets theirs.
    env.catcher.refuse.clear()
    env.db.run('UPDATE mailboxes SET retry_at = 0')
    env.db.run("UPDATE messages SET scheduled_at = 0 WHERE status = 'queued'")
    assert env.drain() == 4


def test_some_recipients_refused(env):
    """One email to two people, one of them gone: it is sent, says so, and only the dead address is stopped."""
    from app.sender import queue_single
    env.catcher.refuse['gone@example.com'] = '550 5.1.1 no such user'
    env.catcher.refuse['picky@example.com'] = BLOCKLISTED
    mid = queue_single(env.db, kind='api', from_email='news@example.com', subject='Hi', html='<p>Hi</p>',
                       to=['ana@example.com', 'gone@example.com', 'picky@example.com'])
    env.engine.tick()
    row = env.db.one('SELECT * FROM messages WHERE id = ?', mid)
    assert row['status'] == 'sent' and 'gone@example.com' in row['error'] and 'picky@example.com' in row['error']
    assert contacts.is_suppressed(env.db, 'gone@example.com')['reason'] == 'bounced'
    assert contacts.is_suppressed(env.db, 'picky@example.com') is None


def test_health_tells_a_blocked_sender_from_a_bad_list(env):
    from app import health, stats
    ts = time.time()

    def fill(type_, detail):
        env.db.run('DELETE FROM messages')
        for i in range(40):
            bad = i < 6
            env.db.run("INSERT INTO messages (id, kind, to_email, to_domain, status, sent_at, bounced_at, bounce_type, "
                       "error, created_at) VALUES (?, 'campaign', ?, 'example.com', ?, ?, ?, ?, ?, ?)",
                       security.new_id(), f'x{i}@example.com', 'bounced' if bad else 'sent', None if bad else ts,
                       ts if bad else None, type_ if bad else '', detail if bad else '', ts)
        return ' '.join(health.stats(env.db)['advice'])
    blocked = fill('blocked', BLOCKLISTED)
    assert 'spamhaus' in blocked and 'Check addresses' not in blocked
    dead = fill('hard', '550 5.1.1 no such user')
    assert 'Check addresses' in dead and 'blocked by the receiving' not in dead
    # Addresses refused while sending never got a sent_at; they count in every table.
    assert stats.by_domain(env.db)[0]['bounced'] == 6 and stats.by_account(env.db)[0]['bounced'] == 6


def test_soft_bounces_count_only_when_in_a_row(env):
    """Two full-mailbox bounces a year apart, with delivered mail between them, are not a dead address."""
    list_id = make_list(env)
    contact = env.db.one("SELECT * FROM contacts WHERE email = 'bob@example.com'")
    ts = time.time() - 40 * 86400

    def send(day, soft):
        mid = security.new_id()
        env.db.run("INSERT INTO messages (id, contact_id, kind, to_email, to_domain, status, sent_at, created_at) "
                   "VALUES (?, ?, 'single', 'bob@example.com', 'example.com', 'sent', ?, ?)",
                   mid, contact['id'], ts + day * 86400, ts + day * 86400)
        if soft:
            bounces.apply_report(env.db, {'kind': 'bounce', 'message_id': mid, 'recipient': 'bob@example.com',
                                          'type': 'soft', 'hard': False, 'detail': '4.2.2 full'})
    assert list_id
    for day, soft in enumerate((True, True, False, True)):
        send(day, soft)
    assert contacts.is_suppressed(env.db, 'bob@example.com') is None
    send(5, True)
    assert contacts.is_suppressed(env.db, 'bob@example.com') is None
    send(6, True)          # three without anything delivered in between
    assert contacts.is_suppressed(env.db, 'bob@example.com')['reason'] == 'bounced'


# -- opt-outs --------------------------------------------------------------------------
def test_unsubscribe_from_another_address_covers_the_lead(env):
    """Ana answers from her private address: the address we mail must be the one that is stopped."""
    from app import replies
    campaign_id = start(env)
    env.drain()
    mid = message_to(env, 'ana@example.com')['id']
    raw = raw_reply('Ana <ana.lopez@private.example>', mid, 'Please unsubscribe me from this list.')
    assert replies.process(env.db, env.db.settings(), raw, 'hello@example.com', '1:1') == 'reply'
    assert contacts.is_suppressed(env.db, 'ana.lopez@private.example')
    assert contacts.is_suppressed(env.db, 'ana@example.com')['reason'] == 'unsubscribed'
    assert env.db.val("SELECT status FROM contacts WHERE email = 'ana@example.com'") == 'unsubscribed'
    assert campaign_id


def _links(e, address):
    message = next(m for m in e.catcher.messages if m['to'] == [address])
    html = body_of(message)
    unsub = re.search(r'https://mail\.example\.com(/campaigns/t/u/[^"]+)"', html).group(1)
    click = re.search(r'https://mail\.example\.com(/campaigns/t/c/[^"]+)"', html).group(1)
    return unsub, click


def test_links_in_delivered_mail_outlive_the_campaign(env):
    campaign_id = start(env)
    env.drain()
    unsub, click = _links(env, 'ana@example.com')
    service.delete_campaign(env.db, campaign_id)
    assert env.db.val('SELECT COUNT(*) FROM messages WHERE campaign_id = ?', campaign_id) == 0

    page = env.client.get(unsub)
    assert page.status_code == 200 and 'ana@example.com' in page.text
    one_click = env.client.post(unsub, data={'List-Unsubscribe': 'One-Click'})
    assert one_click.status_code == 200
    assert contacts.is_suppressed(env.db, 'ana@example.com')['reason'] == 'unsubscribed'

    followed = env.client.get(click)
    assert followed.status_code == 302 and followed.headers['Location'] == 'https://shop.example.com/offer?x=1&y=2'
    # A spam report about it still stops the address.
    bounces.apply_report(env.db, {'kind': 'complaint', 'message_id': unsub.split('/')[-2], 'recipient': None,
                                  'hard': False, 'detail': 'abuse'})
    assert contacts.is_suppressed(env.db, 'ana@example.com')['reason'] == 'complained'
    # A made-up id is still refused.
    assert env.client.get(unsub[:-3] + 'abc').status_code == 404


def test_a_complaint_is_never_softened(env):
    make_list(env)
    contacts.suppress(env.db, 'ana@example.com', 'complained', 'spam')
    contacts.suppress(env.db, 'ana@example.com', 'unsubscribed', 'Used the unsubscribe link')
    assert contacts.is_suppressed(env.db, 'ana@example.com')['reason'] == 'complained'
    assert env.db.val("SELECT status FROM contacts WHERE email = 'ana@example.com'") == 'complained'


def test_an_approved_email_is_not_sent_to_someone_who_left(env):
    from app.sender import queue_single
    make_list(env)
    mid = queue_single(env.db, kind='agent', from_email='news@example.com', to=['ana@example.com'], subject='Hi',
                       html='<p>Hi</p>', status='pending_approval')
    contacts.suppress(env.db, 'ana@example.com', 'unsubscribed', 'Used the unsubscribe link')
    service.approve_message(env.db, mid)
    env.drain()
    assert env.catcher.messages == []
    assert env.db.val('SELECT status FROM messages WHERE id = ?', mid) == 'failed'
    # An answer to something they wrote themselves still goes out.
    queue_single(env.db, kind='reply', from_email='news@example.com', to=['ana@example.com'], subject='Re: Hi',
                 html='<p>You are off the list.</p>')
    env.drain()
    assert len(env.catcher.messages) == 1


def test_the_postal_address_is_kept_with_a_custom_unsubscribe_link(env):
    start(env, html='<p>Hi {{first_name|there}}</p><p><a href="{{unsubscribe_url}}">Leave this list</a></p>')
    env.drain()
    message = next(m for m in env.catcher.messages if m['to'] == ['ana@example.com'])
    for subtype in ('html', 'plain'):
        body = body_of(message, subtype)
        assert body.count('1 Test Street, Testville') == 1, subtype
    assert body_of(message).count('/t/u/') == 1


def test_a_missing_postal_address_is_reported_before_sending(env):
    campaign_id = make_campaign(env, make_list(env))

    def titles():
        report = service.check_campaign(env.db, env.cfg, env.db.settings(), service.get_campaign(env.db, campaign_id))
        return [f['title'] for f in report['findings']]
    assert 'No postal address' not in titles()
    env.db.set_setting('postal_address', '')
    assert 'No postal address' in titles()


# -- outside servers -------------------------------------------------------------------
class _Hook(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length') or 0))
        _Hook.seen.append(self.path)
        self.send_response(200)
        self.end_headers()

    do_GET = do_POST

    def log_message(self, *args):
        pass


@pytest.fixture
def inside():
    """A service on this machine's own network."""
    _Hook.seen = []
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_a_webhook_name_that_moves_inside_is_refused_at_delivery(env, inside):
    """The name was public when it was saved; now it points at this server's own network."""
    env.db.run("INSERT INTO webhooks (url, secret, events, created_at) VALUES (?, 's', '*', 0)",
               f'http://localhost:{inside.server_port}/hook')
    env.db.run("INSERT INTO webhook_deliveries (webhook_id, event_type, body, created_at) "
               "VALUES (1, 'email.sent', '{}', ?)", time.time())
    events.deliver_webhooks(env.db)
    assert _Hook.seen == []
    row = env.db.one('SELECT * FROM webhook_deliveries')
    assert row['status'] == 'pending' and 'private' in row['response']
    env.db.run('UPDATE webhook_deliveries SET next_attempt_at = 0')
    events.deliver_webhooks(env.db, allow_private=True)      # CAMPAIGNS_WEBHOOK_PRIVATE=1
    assert _Hook.seen == ['/hook']


def test_the_website_reader_checks_the_address_it_connects_to(env, inside, monkeypatch):
    monkeypatch.setattr(leadtools, '_public_host', lambda host: True)    # the first lookup said "public"
    monkeypatch.setattr(leadtools, 'ALLOWED_PORTS', (None, inside.server_port), raising=False)
    with pytest.raises(leadtools.ToolError):
        leadtools._safe_get(f'http://localhost:{inside.server_port}/admin')
    assert _Hook.seen == []


def test_a_slow_webhook_does_not_hold_up_sending(tmp_path, env):
    from app import worker
    release = threading.Event()

    class Slow(_Hook):
        def do_POST(self):
            release.wait(20)
            super().do_POST()
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env.cfg.WEBHOOK_PRIVATE = True
    env.db.run("INSERT INTO webhooks (url, secret, events, created_at) VALUES (?, 's', '*', 0)",
               f'http://127.0.0.1:{server.server_port}/hook')
    stop = threading.Event()
    thread = threading.Thread(target=worker.run, args=(env.cfg, stop), daemon=True)
    try:
        start(env)
        thread.start()
        deadline = time.time() + 8
        while time.time() < deadline and len(env.catcher.messages) < 4:
            env.db.run('UPDATE campaigns SET next_send_at = 0')
            time.sleep(0.1)
        assert len(env.catcher.messages) == 4
    finally:
        release.set()
        stop.set()
        thread.join(timeout=30)
        server.shutdown()
        server.server_close()


# -- forms and API ---------------------------------------------------------------------
def test_long_ai_previews_survive_the_redirect(env, monkeypatch):
    """Browsers drop a cookie over 4 KB without a word, so nothing long may live in the session."""
    import random
    rng = random.Random(7)
    bodies = [' '.join(''.join(rng.choices('abcdefghijklmnopqrstuvwxyz', k=7)) for _ in range(300)) for _ in range(3)]
    campaign_id = make_campaign(env, make_list(env), ai_mode='full')
    people = env.db.q('SELECT * FROM contacts ORDER BY id LIMIT 3')
    monkeypatch.setattr(writer, 'preview', lambda *a, **k: [
        {'contact': c, 'subject': f'S{i}', 'body': bodies[i], 'error': ''} for i, c in enumerate(people)])
    fields = {k: service.get_campaign(env.db, campaign_id)[k] for k in ('name', 'subject', 'html', 'list_id', 'ai_mode')}
    response = env.post(f'/campaigns/{campaign_id}/save', action='ai_preview', **fields)
    assert response.status_code == 302
    assert all(len(c) < 4000 for c in response.headers.getlist('Set-Cookie'))
    page = env.client.get(f'/campaigns/campaigns/{campaign_id}').text
    assert all(body[:60] in page for body in bodies)
    assert bodies[0][:60] not in env.client.get(f'/campaigns/campaigns/{campaign_id}').text   # shown once


@pytest.fixture
def api(env):
    plain, prefix, hashed = security.new_api_key()
    env.db.run("INSERT INTO api_keys (name, prefix, key_hash, created_at) VALUES ('t', ?, ?, 0)", prefix, hashed)

    def call(method, path, body=None, **headers):
        return env.client.open(f'/campaigns/api{path}', method=method, json=body,
                               headers={'Authorization': f'Bearer {plain}', **headers})
    return call


def test_api_contacts_are_updated_and_respect_opt_outs(env, api):
    first = api('POST', '/contacts', {'email': 'zoe@example.com', 'first_name': 'Zoe', 'properties': {'plan': 'free',
                                                                                                    'city': 'Oslo'}})
    assert first.status_code == 200
    again = api('POST', '/contacts', {'email': 'ZOE@example.com', 'last_name': 'Berg', 'properties': {'plan': 'pro'}})
    assert again.get_json()['id'] == first.get_json()['id']
    row = env.db.one("SELECT * FROM contacts WHERE email = 'zoe@example.com'")
    assert (row['first_name'], row['last_name']) == ('Zoe', 'Berg')
    assert json.loads(row['fields']) == {'plan': 'pro', 'city': 'Oslo'}

    contacts.suppress(env.db, 'left@example.com', 'unsubscribed', 'earlier')
    api('POST', '/contacts', {'email': 'left@example.com'})
    assert env.db.val("SELECT status FROM contacts WHERE email = 'left@example.com'") == 'unsubscribed'


def test_two_requests_with_one_idempotency_key_send_one_email(env, api, monkeypatch):
    """Both requests look before either has stored: the second must get the first one's id, not an error."""
    from app.views import api as api_module
    body = {'from': 'news@example.com', 'to': 'ana@example.com', 'subject': 'Receipt', 'text': 'Thanks'}
    real = api_module.queue_single
    winner = {}

    def racing(db, **fields):
        if not winner:
            winner['id'] = real(db, **dict(fields))
        return real(db, **fields)
    monkeypatch.setattr(api_module, 'queue_single', racing)
    response = api('POST', '/emails', body, **{'Idempotency-Key': 'order-1'})
    assert response.status_code == 200 and response.get_json()['id'] == winner['id']
    assert env.db.val("SELECT COUNT(*) FROM messages WHERE kind = 'api'") == 1


def test_a_copied_campaign_keeps_each_leads_own_email(env):
    from app import perlead
    campaign_id = make_campaign(env, make_list(env), ai_mode='own')
    ana = env.db.val("SELECT id FROM contacts WHERE email = 'ana@example.com'")
    perlead.save_one(env.db, campaign_id, ana, 'Only for Ana', 'Hi Ana, this one is yours.')
    copy = service.duplicate_campaign(env.db, campaign_id)
    assert env.db.val('SELECT body FROM personalizations WHERE campaign_id = ? AND contact_id = ?', copy, ana) \
        == 'Hi Ana, this one is yours.'


def test_the_number_of_recipients_counts_nobody_twice(env):
    """Ana was left out and later unsubscribed: that is one person fewer, not two."""
    from app import agent, review
    campaign_id = make_campaign(env, make_list(env))
    for address in ('ana@example.com', 'bob@example.com'):
        env.db.run('INSERT INTO campaign_skips (campaign_id, contact_id, created_at) SELECT ?, id, 0 FROM contacts WHERE email = ?',
                   campaign_id, address)
    contacts.suppress(env.db, 'ana@example.com', 'unsubscribed', '')
    assert review.counts(env.db, service.get_campaign(env.db, campaign_id)) == {'total': 3, 'left_out': 1, 'included': 2}
    text, failed = agent.Toolbox(env.db, env.cfg).run('schedule_campaign', {'campaign_id': campaign_id})
    assert not failed and json.loads(text)['recipients'] == 2


def test_password_form_does_not_redirect_elsewhere(env):
    response = env.post('/me/password', current='secret-pw', new='longer-password-1', confirm='longer-password-1',
                        next='https://evil.example/login')
    assert response.status_code == 302 and 'evil.example' not in response.headers['Location']


# -- backups ---------------------------------------------------------------------------
def test_backup_and_restore_round_trip(tmp_path):
    """manage.sh runs for real, with a stand-in for docker that works on the same files."""
    deploy = tmp_path / 'deploy'
    for folder in ('data/campaigns', 'data/redis', 'data/admin', 'overrides/nginx'):
        (deploy / folder).mkdir(parents=True)
    (deploy / 'manage.sh').write_text((ROOT / 'deploy/manage.sh').read_text())
    (deploy / 'homing.env').write_text('SECRET_KEY=topsecret\n')
    (deploy / '.env').write_text('COMPOSE_PROJECT_NAME=homing\n')
    (deploy / 'data/redis/dump.rdb').write_text('cache')
    (deploy / 'data/admin/main.db').write_text('mailboxes')
    db = sqlite3.connect(deploy / 'data/campaigns/campaigns.db')
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE t (v TEXT)')
    db.execute("INSERT INTO t VALUES ('before')")
    db.commit()                      # still only in the write-ahead log
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    docker = bin_dir / 'docker'
    docker.write_text('#!/usr/bin/env bash\n'
                      '# docker compose exec -T campaigns python -c CODE, run on the files directly\n'
                      'if [ "$2" = exec ]; then shift 5; code=${2//\\/data\\//data/campaigns/}; exec python3 -c "$code"; fi\n'
                      'exit 0\n')
    docker.chmod(0o755)
    env_vars = {'PATH': f'{bin_dir}:/usr/bin:/bin'}

    def manage(*args, stdin=''):
        return subprocess.run(['bash', str(deploy / 'manage.sh'), *args], cwd=deploy, env=env_vars, input=stdin,
                              capture_output=True, text=True, timeout=60)
    result = manage('backup')
    assert result.returncode == 0, result.stdout + result.stderr
    archive = next((deploy / 'backups').glob('*.tar.gz'))
    assert archive.stat().st_mode & 0o077 == 0            # holds every password of the installation
    names = tarfile.open(archive).getnames()
    assert 'homing.env' in names and '.env' in names and 'data/admin/main.db' in names
    assert 'data/campaigns/backup.db' in names
    assert not [n for n in names if n.startswith('data/redis/') or n.endswith(('-wal', '-shm'))]
    assert 'data/campaigns/campaigns.db' not in names     # the consistent copy is in there instead
    assert not (deploy / 'data/campaigns/backup.db').exists()

    db.execute("UPDATE t SET v = 'after'")
    db.commit()
    db.close()
    (deploy / 'homing.env').write_text('SECRET_KEY=changed\n')
    (deploy / 'data/admin/later.txt').write_text('made after the backup')
    assert manage('restore', str(archive.relative_to(deploy)), stdin='no\n').returncode != 0
    result = manage('restore', str(archive.relative_to(deploy)), stdin='YES\n')
    assert result.returncode == 0, result.stdout + result.stderr
    assert (deploy / 'homing.env').read_text() == 'SECRET_KEY=topsecret\n'
    restored = sqlite3.connect(deploy / 'data/campaigns/campaigns.db')
    assert restored.execute('SELECT v FROM t').fetchone()[0] == 'before'
    restored.close()
    assert not (deploy / 'data/admin/later.txt').exists()  # not a mix of two states
    kept = next(deploy.glob('data.before-restore-*'))
    assert (kept / 'admin/later.txt').exists()             # and the restore itself can be undone

    # With the campaign service down, its files go in as they are, with the write-ahead log.
    docker.write_text('#!/usr/bin/env bash\n[ "$2" = exec ] && exit 1\nexit 0\n')
    (deploy / 'data/campaigns/campaigns.db-wal').write_text('latest changes')
    archive.unlink()
    result = manage('backup')
    assert result.returncode == 0, result.stdout + result.stderr
    names = tarfile.open(next((deploy / 'backups').glob('*.tar.gz'))).getnames()
    assert {'data/campaigns/campaigns.db', 'data/campaigns/campaigns.db-wal'} <= set(names)


assert HTML and parsed     # used through the shared fixtures


# -- a resolver that lies --------------------------------------------------------------
class _Resolver:
    """known: {(name, type): [answers]}; anything else does not exist."""
    known = {}

    def resolve(self, name, kind):
        import dns.resolver
        if (name, kind) not in self.known:
            raise dns.resolver.NXDOMAIN()
        return self.known[(name, kind)]


class _MX:
    preference = 10

    def __init__(self, host):
        self.exchange = self
        self.host = host

    def to_text(self):
        return self.host


def test_a_broken_resolver_does_not_empty_the_list(env, monkeypatch):
    """Some resolvers answer "no such domain" to everything. One that says so about gmail.com proves
    nothing about a lead: the addresses are unknown, not dead, and nothing is remembered about them."""
    monkeypatch.setattr(leadtools, '_resolver', _Resolver)
    monkeypatch.setattr(leadtools, '_dns_ok', None)
    monkeypatch.setattr(_Resolver, 'known', {})
    assert leadtools.dns_reachable() is False
    assert leadtools.check_domain(env.db, 'acme.test')['mail'] is None
    assert env.db.val("SELECT COUNT(*) FROM domain_checks WHERE domain = 'acme.test'") == 0

    # A working resolver knows gmail.com, so its "no such domain" about another one counts.
    monkeypatch.setattr(leadtools, '_dns_ok', None)
    monkeypatch.setattr(_Resolver, 'known', {('gmail.com', 'MX'): [_MX('gmail-smtp-in.l.google.com.')],
                                             ('nomail.test', 'MX'): [_MX('.')]})
    assert leadtools.dns_reachable() is True
    assert leadtools.check_domain(env.db, 'acme.test')['mail'] is False
    assert leadtools.check_domain(env.db, 'nomail.test')['mail'] is False
