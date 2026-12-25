"""Bounce and spam-complaint processing.

Reads a mailbox over IMAP, understands delivery status notifications
(RFC 3464) and abuse feedback reports (RFC 5965), and updates the message,
the contact and the suppression list.
"""
import email
import email.policy
import imaplib
import logging
import re
import ssl

from . import contacts, events
from .db import now

log = logging.getLogger('campaigns.bounces')

REF_RE = re.compile(r'X-Message-Ref:\s*([0-9a-f]{32})', re.IGNORECASE)
VERP_RE = re.compile(r'\+([0-9a-f]{32})@', re.IGNORECASE)
MSGID_RE = re.compile(r'Message-ID:\s*<([0-9a-f]{32})@', re.IGNORECASE)
ADDR_RE = re.compile(r'[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
SOFT_BOUNCE_LIMIT = 3

# What a refusal is about. Only a dead address may cost a lead their place on the list; a server
# that refuses *us* (a blocklist, a missing DKIM record, a used-up daily limit) says nothing about them.
_STATUS_RE = re.compile(r'(?<![\d.])([245]\.\d{1,3}\.\d{1,3})(?![\d.]*\d)')
_ADDRESS_RE = re.compile(r'[\w.+-]+@[\w.-]+')
_CODE_RE = re.compile(r'(?:^|[\s:;])([245]\d\d)(?=[ -])')
_SIZE_RE = re.compile(r'(?i)(message|mail|content) (size|is too (large|big)|too (large|big))|size limit')
_LIMIT_RE = re.compile(
    r'(?i)submissionquotaexceeded|(daily|hourly)\s+(\w+\s+){0,3}(limit|quota)|'
    r'(sending|outgoing)\s+(rate\s+)?(limit|quota)s?\b|unusual sending activity')
_FULL_RE = re.compile(r'(?i)\b(mailbox|inbox|account|quota)\b.{0,40}\b(full|over ?quota|exceeded|size limit)\b|'
                      r'\bover quota\b|out of storage')
_SENDER_RE = re.compile(r'(?i)\bsender\b.{0,30}\b(rejected|denied|invalid|unknown|blocked|not|cannot be verified)\b|'
                        r'bad outbound sender|return[- ]path')
_BLOCKLIST_RE = re.compile(r'(?i)block ?list|black ?list|spamhaus|spamcop|barracuda|\bsorbs\b|\bdnsbl\b|\brbl\b|'
                           r'client host|\breputation\b|\bblocked\b|\bblock list\b|(?<!not )\blisted (at|in|on|by)\b')
_DEAD_RE = re.compile(
    r"(?i)\b(user|recipient|mailbox|account|address)\b.{0,60}?\b(unknown|not found|does ?n[o'\u2019]?t exist|not exist|"
    r"unavailable|invalid|inactive|no longer|not listed|disabled)\b|"
    r"\b(unknown|invalid|no such) (local )?(user|recipient|mailbox|address|person|account|domain)\b|"
    r"\bno mailbox\b|\bnot a valid (mailbox|user|recipient)\b|doesn['\u2019]?t have an? \S+ account|"
    r"\b(domain|host)( or domain)?( name)? (does not exist|not found)\b")
_POLICY_RE = re.compile(r'(?i)\bpolicy\b|\bspam\b|relay|authenticat|\bspf\b|\bdkim\b|\bdmarc\b|\bdenied\b|\bbanned\b|'
                        r'too many|\brate\b|\bcontent\b|\bvirus\b|not (allowed|permitted|authori[sz]ed)|prohibit|'
                        r'reverse dns|\bptr\b')

_BY_STATUS = {
    '5.1.1': 'hard', '5.1.2': 'hard', '5.1.3': 'hard', '5.1.6': 'hard', '5.1.10': 'hard',   # no such address
    '5.2.1': 'soft', '5.2.2': 'soft', '5.2.121': 'soft', '5.2.122': 'soft',   # switched off, full, too much mail
    '5.1.7': 'blocked', '5.1.8': 'blocked',                                   # our own address is refused
    '5.2.3': 'blocked', '5.3.4': 'blocked',                                   # this message is too large
    '5.1.90': 'limit', '5.4.5': 'limit',                                      # our own provider's daily limit
}


def classify(status, text):
    """What a refusal means for the address:
    hard     it does not exist: never mail it again
    soft     temporary, or a full mailbox: give up after a few in a row
    blocked  the receiver refuses this sender or this message; the address may be fine
    limit    our own provider accepts nothing more from this account for now
    """
    text = _ADDRESS_RE.sub('', text or '')   # someone at spam@ or full@ must not sway the wording
    if not status:
        found = _STATUS_RE.search(text)
        status = found.group(1) if found else ''
    found = _CODE_RE.search(text)
    code = found.group(1) if found else ''
    if status.startswith('4') or (not status and code.startswith('4')):
        return 'soft'
    major = '.'.join(status.split('.')[:2])
    detail = status.split('.')[2] if status.count('.') == 2 else ''
    # First the codes that leave no doubt; the wording differs per provider and only fills the gaps.
    if status in _BY_STATUS:
        return _BY_STATUS[status]
    if _LIMIT_RE.search(text):
        return 'limit'
    if _FULL_RE.search(text):
        return 'soft'
    if _SIZE_RE.search(text) or _SENDER_RE.search(text):
        return 'blocked'
    if major == '5.1' and detail != '0':
        return 'hard'
    if _BLOCKLIST_RE.search(text):
        return 'blocked'
    if _DEAD_RE.search(text):
        return 'hard'
    if major == '5.4':
        return 'hard' if detail in ('1', '4', '310') else 'soft'
    if major in ('5.2', '5.3'):
        return 'soft'
    if major in ('5.5', '5.6', '5.7') or _POLICY_RE.search(text) or code == '554':
        return 'blocked'
    return 'soft' if code == '552' else 'hard'


def parse_report(raw):
    """Classifies a mailbox message.

    Returns None for ordinary mail, otherwise a dict with
    kind ('bounce' | 'complaint'), message_id, recipient, type (hard | soft |
    blocked, for bounces), hard, detail.
    """
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    text = raw.decode('utf-8', 'replace')
    report_type = (msg.get_param('report-type') or '').lower() if msg.get_content_type() == 'multipart/report' else ''

    message_id = None
    for pattern in (REF_RE, MSGID_RE):
        found = pattern.search(text)
        if found:
            message_id = found.group(1).lower()
            break
    if message_id is None:
        for header in ('Delivered-To', 'X-Original-To', 'To'):
            found = VERP_RE.search(str(msg.get(header, '')))
            if found:
                message_id = found.group(1).lower()
                break

    status = action = diagnostic = recipient = ''
    feedback = False
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype in ('message/delivery-status', 'message/feedback-report'):
            feedback = feedback or ctype == 'message/feedback-report'
            body = part.as_string()
            status = status or _field(body, 'Status')
            action = action or _field(body, 'Action')
            diagnostic = diagnostic or _field(body, 'Diagnostic-Code')
            recipient = recipient or _address(_field(body, 'Original-Rcpt-To') or _field(body, 'Final-Recipient')
                                              or _field(body, 'Original-Recipient'))

    if report_type == 'feedback-report' or feedback:
        return {'kind': 'complaint', 'message_id': message_id, 'recipient': recipient, 'hard': True,
                'detail': 'Recipient marked the message as spam'}

    sender = str(msg.get('From', '')).lower()
    looks_like_dsn = (report_type == 'delivery-status' or status
                      or 'mailer-daemon' in sender or 'postmaster' in sender)
    if not looks_like_dsn:
        return None
    if action.lower() in ('delayed', 'delivered', 'relayed', 'expanded'):
        return None
    if not status:
        found = re.search(r'\b([245]\.\d{1,3}\.\d{1,3})\b', text)
        status = found.group(1) if found else ''
        if not status:
            found = re.search(r'\b(5\d\d|4\d\d)[ -]', text)
            status = (found.group(1)[0] + '.0.0') if found else ''
    if not status and not message_id:
        return None
    # Without a diagnostic line, the explanation is in the part people read.
    reason = diagnostic or _readable(msg)
    type_ = classify(status, reason)
    if type_ == 'limit':
        type_ = 'blocked'   # it did leave here; somebody further on ran out
    return {'kind': 'bounce', 'message_id': message_id, 'recipient': recipient, 'type': type_, 'hard': type_ == 'hard',
            'detail': ' '.join(f'{status} {diagnostic}'.split())[:500]}


def _readable(msg):
    part = msg.get_body(preferencelist=('plain',))
    try:
        return part.get_content()[:4000] if part is not None else ''
    except (LookupError, ValueError, KeyError, AttributeError):
        return ''


def _field(body, name):
    found = re.search(rf'(?im)^{re.escape(name)}:\s*(.+(?:\n[ \t].+)*)', body)
    return ' '.join(found.group(1).split()) if found else ''


def _address(value):
    found = ADDR_RE.search(value or '')
    return found.group(0).lower() if found else ''


def record_bounce(db, message, type_, detail, address=None):
    """Marks a message as bounced and decides what that means for its recipient."""
    ts = now()
    address = address or message['to_email']
    with db.tx():
        db.run("UPDATE messages SET status = 'bounced', bounced_at = ?, bounce_type = ?, error = ? WHERE id = ?",
               ts, type_, detail, message['id'])
        events.record(db, message, 'bounced', detail=detail, extra={'bounce': {'type': type_}})
        if type_ == 'hard':
            contacts.suppress(db, address, 'bounced', detail)
        elif type_ == 'soft':
            count = _soft_streak(db, address, message['id'])
            db.run('UPDATE contacts SET soft_bounces = ? WHERE email = ?', count, address)
            if count >= SOFT_BOUNCE_LIMIT:
                contacts.suppress(db, address, 'bounced', f'{count} soft bounces in a row: {detail}')


def _soft_streak(db, address, message_id):
    """How many of the latest emails to an address, up to this one, bounced softly in a row."""
    streak = 0
    for row in db.q("SELECT bounce_type FROM messages WHERE to_email = ? AND bounce_type != 'blocked' "
                    "AND COALESCE(sent_at, bounced_at) <= (SELECT COALESCE(sent_at, bounced_at) FROM messages "
                    "WHERE id = ?) ORDER BY COALESCE(sent_at, bounced_at) DESC, rowid DESC LIMIT ?",
                    address, message_id, SOFT_BOUNCE_LIMIT):
        if row['bounce_type'] != 'soft':
            break
        streak += 1
    return streak


def apply_report(db, report):
    """Applies a parsed report. Returns True when it matched a message."""
    message = None
    if report.get('message_id'):
        message = db.one('SELECT * FROM messages WHERE id = ?', report['message_id'])
    if message is None and report.get('recipient'):
        message = db.one('SELECT * FROM messages WHERE to_email = ? AND sent_at IS NOT NULL '
                         'ORDER BY sent_at DESC LIMIT 1', report['recipient'])
    if message is None:
        # The campaign was deleted, but what the report says about the address still counts.
        left = db.val('SELECT email FROM sent_mail WHERE message_id = ?', report.get('message_id') or '')
        if left and (report['kind'] == 'complaint' or report['hard']):
            contacts.suppress(db, left, 'complained' if report['kind'] == 'complaint' else 'bounced', report['detail'])
        return bool(left)
    ts = now()
    address = message['to_email']
    with db.tx():
        if report['kind'] == 'complaint':
            if message['complained_at'] is None:
                db.run("UPDATE messages SET status = 'complained', complained_at = ? WHERE id = ?", ts, message['id'])
                events.record(db, message, 'complained', detail=report['detail'])
            contacts.suppress(db, address, 'complained', report['detail'])
            return True
        if message['bounced_at'] is not None:
            return True
        record_bounce(db, message, report.get('type') or ('hard' if report['hard'] else 'soft'), report['detail'])
    return True


def poll(db, cfg, settings):
    """Processes unread messages in the bounce mailbox. Returns a result dict."""
    user = (settings.get('imap_user') or '').strip()
    password = settings.get('imap_password') or ''
    if not user or not password:
        return {'configured': False}
    host = settings.get('imap_host') or cfg.IMAP_HOST
    port = int(settings.get('imap_port') or cfg.IMAP_PORT)
    context = ssl.create_default_context()
    if settings.get('imap_verify_tls') != '1':
        # Inside the compose network the server is reached by its service
        # name, which never matches the public certificate.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    result = {'configured': True, 'seen': 0, 'bounces': 0, 'complaints': 0, 'unmatched': 0}
    conn = None
    try:
        if port == 143:
            conn = imaplib.IMAP4(host, port, timeout=30)
            conn.starttls(ssl_context=context)
        else:
            conn = imaplib.IMAP4_SSL(host, port, ssl_context=context, timeout=30)
        conn.login(user, password)
        conn.select('INBOX')
        status, data = conn.search(None, 'UNSEEN')
        numbers = data[0].split() if status == 'OK' and data and data[0] else []
        for number in numbers[:200]:
            status, parts = conn.fetch(number, '(RFC822)')
            if status != 'OK' or not parts or not isinstance(parts[0], tuple):
                continue
            result['seen'] += 1
            try:
                report = parse_report(parts[0][1])
                if report is None:
                    continue
                if apply_report(db, report):
                    result['bounces' if report['kind'] == 'bounce' else 'complaints'] += 1
                else:
                    result['unmatched'] += 1
            except Exception:  # one unreadable report must not stop the rest
                log.exception('could not process report %s', number)
            finally:
                conn.store(number, '+FLAGS', '\\Seen')
        result['ok'] = True
    except (OSError, imaplib.IMAP4.error) as exc:
        result['ok'] = False
        result['error'] = f'{type(exc).__name__}: {exc}'[:300]
    finally:
        if conn is not None:
            try:
                conn.logout()
            except (OSError, imaplib.IMAP4.error):
                pass
    return result
