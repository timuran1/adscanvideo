"""Verified email login, single-use links and private aggregate signup metrics."""
import hashlib
import os
import re
import secrets
import time
from html import escape
import requests
import welcome_email
from flask import request, jsonify


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def configured():
    return os.getenv('ADSCAN_EMAIL_AUTH_ENABLED') == '1' and bool(os.getenv('RESEND_API_KEY') and os.getenv('RESEND_FROM'))


def install(app, connect, owner, ip_key):
    with connect() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS email_accounts (email TEXT PRIMARY KEY, owner TEXT UNIQUE NOT NULL, created REAL NOT NULL, verified REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS email_login_links (hash TEXT PRIMARY KEY, email TEXT NOT NULL, source_owner TEXT NOT NULL, ip TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, consumed REAL, status TEXT NOT NULL, consent INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS email_sessions (hash TEXT PRIMARY KEY, owner TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS email_owner_aliases (source TEXT PRIMARY KEY, owner TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS email_preferences (hash TEXT PRIMARY KEY, email TEXT NOT NULL, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS email_consents (email TEXT PRIMARY KEY, opted_in INTEGER NOT NULL DEFAULT 0, confirmed_at REAL, updated REAL NOT NULL);
        ''')
        columns = {row[1] for row in db.execute('PRAGMA table_info(email_login_links)')}
        if 'code_hash' not in columns:
            db.execute('ALTER TABLE email_login_links ADD COLUMN code_hash TEXT')
        if 'code_attempts' not in columns:
            db.execute('ALTER TABLE email_login_links ADD COLUMN code_attempts INTEGER NOT NULL DEFAULT 0')
        welcome_email.install_schema(db)

    def resolve_reference(db, who):
        row = db.execute('SELECT owner FROM email_owner_aliases WHERE source=?', (who,)).fetchone()
        return row[0] if row else who

    def resolve_token(token):
        hashed = digest(token)
        with connect() as db:
            if token.startswith('as_'):
                row = db.execute('SELECT owner FROM email_sessions WHERE hash=? AND expires>?', (hashed,time.time())).fetchone()
                return row[0] if row else None
            # Retired anonymous keys must not gain access to a verified email account.
            if db.execute('SELECT 1 FROM email_owner_aliases WHERE source=?', (hashed,)).fetchone():
                return None
        return hashed

    def account_email(who):
        with connect() as db:
            row = db.execute('SELECT email FROM email_accounts WHERE owner=?',(who,)).fetchone()
        return row[0] if row else None

    @app.post('/api/auth/email')
    def request_email_login():
        if not configured():
            return jsonify(error='Email sign in is temporarily unavailable.'),503
        body = request.get_json(silent=True) or {}
        if not isinstance(body,dict):
            return jsonify(error='Enter a valid email address.'),400
        email = body.get('email','')
        consent = body.get('marketing_opt_in',False)
        if not isinstance(email,str) or len(email)>254 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email.strip()) or not isinstance(consent,bool):
            return jsonify(error='Enter a valid email address and preference.'),400
        email = email.strip().lower()
        source,_ = owner(True)
        if not source:
            return jsonify(error='Reload the analyzer before signing in.'),401
        raw=secrets.token_urlsafe(32); now=time.time(); hashed=digest(raw)
        # The same email carries a six-digit code for the browser that asked, so the
        # visitor can finish on the page without opening the link.
        code=f'{secrets.randbelow(10**6):06d}'
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            recent = db.execute('SELECT COUNT(*) FROM email_login_links WHERE created>? AND (email=? OR ip=?)',(now-3600,email,ip_key())).fetchone()[0]
            short = db.execute('SELECT 1 FROM email_login_links WHERE created>? AND (email=? OR ip=?)',(now-60,email,ip_key())).fetchone()
            if recent>=5 or short:
                return jsonify(error='Please wait before requesting another sign in email.'),429
            db.execute('INSERT INTO email_login_links(hash,email,source_owner,ip,created,expires,consumed,status,consent,code_hash) VALUES(?,?,?,?,?,?,NULL,?,?,?)',(hashed,email,source,ip_key(),now,now+900,'pending',int(consent),digest(hashed+':'+code)))
        link='https://adscanvideo.com/login/#'+raw
        text='Your AdScanVideo sign in code: '+code+'\n\nEnter it on the page where you asked to sign in. Or open this link instead:\n'+link+'\n\nThe code and the link expire in 15 minutes and work once. Use the browser where you analyzed your video to keep that report in your account. If you did not request this, ignore this email.'
        if consent:
            text+='\n\nYou requested occasional AdScanVideo tips. Signing in confirms that preference. You can unsubscribe anytime from your email preferences.'
        payload={'from':os.environ['RESEND_FROM'],'to':[email],'subject':code+' is your AdScanVideo sign in code','text':text,'html':'<p>Your AdScanVideo sign in code:</p><p style="font-size:28px;font-weight:700;letter-spacing:4px">'+code+'</p><p>Enter it on the page where you asked to sign in. Or <a href="'+escape(link,quote=True)+'">sign in with this link</a> instead.</p><p>'+escape(text.split('\n\n',2)[-1]).replace('\n','<br>')+'</p>'}
        try:
            sent=requests.post('https://api.resend.com/emails',headers={'Authorization':'Bearer '+os.environ['RESEND_API_KEY'],'Idempotency-Key':'login-'+hashed},json=payload,timeout=15)
            sent.raise_for_status()
            if not sent.json().get('id'):
                raise ValueError('No acceptance ID')
        except (requests.RequestException,ValueError):
            with connect() as db:db.execute("UPDATE email_login_links SET status='failed' WHERE hash=?",(hashed,))
            return jsonify(error='Could not send the sign in email. Please wait a minute and try again.'),502
        with connect() as db:db.execute("UPDATE email_login_links SET status='accepted' WHERE hash=?",(hashed,))
        return jsonify(message='We emailed you a 6-digit code. Enter it here. It expires in 15 minutes.',code_sign_in=True),202

    def complete_login(db,link_hash,email,requested_source,consent,source,now):
        # Runs inside the caller's write transaction once a link or code is proven.
        session='as_'+secrets.token_urlsafe(32)
        account=db.execute('SELECT owner FROM email_accounts WHERE email=?',(email,)).fetchone()
        canonical=account[0] if account else digest(secrets.token_urlsafe(32))
        if not account:
            db.execute('INSERT INTO email_accounts VALUES(?,?,?,?)',(email,canonical,now,now))
            welcome_email.enqueue(db,email,now)
        # Only attach this browser's proven anonymous holdings. Never attach a
        # different signed-in account or retain an old anonymous key as login.
        migrated=False
        if source and source==requested_source and source!=canonical and not db.execute('SELECT 1 FROM email_accounts WHERE owner=?',(source,)).fetchone():
            for table in ('access','payments','checkouts','subscription_checkouts','subscriptions','subscription_periods','export_unlocks','report_emails','studio_assets','studio_jobs'):
                db.execute('UPDATE '+table+' SET owner=? WHERE owner=?',(canonical,source))
            db.execute('INSERT OR REPLACE INTO email_owner_aliases VALUES(?,?)',(source,canonical));migrated=True
        db.execute('UPDATE email_login_links SET consumed=? WHERE hash=?',(now,link_hash))
        db.execute('INSERT INTO email_sessions VALUES(?,?,?,?)',(digest(session),canonical,now,now+30*86400))
        if consent:
            db.execute('INSERT INTO email_consents VALUES(?,1,?,?) ON CONFLICT(email) DO UPDATE SET opted_in=1,confirmed_at=excluded.confirmed_at,updated=excluded.updated',(email,now,now))
        return jsonify(owner_token=session,email=email,new_signup=not bool(account),reports_attached=migrated)

    @app.post('/api/auth/verify')
    def verify_email_login():
        body=request.get_json(silent=True) or {}
        raw=body.get('token','') if isinstance(body,dict) else ''
        if not isinstance(raw,str) or not re.fullmatch(r'[A-Za-z0-9_-]{40,64}',raw):
            return jsonify(error='This sign in link is invalid or expired.'),400
        source,_=owner(True);now=time.time()
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT email,source_owner,consent FROM email_login_links WHERE hash=? AND expires>? AND consumed IS NULL AND status='accepted'",(digest(raw),now)).fetchone()
            if not row:
                return jsonify(error='This sign in link is invalid or expired. Request a new link.'),400
            email,requested_source,consent=row
            return complete_login(db,digest(raw),email,requested_source,consent,source,now)

    @app.post('/api/auth/code')
    def verify_email_code():
        body=request.get_json(silent=True) or {}
        email=body.get('email','') if isinstance(body,dict) else ''
        code=body.get('code','') if isinstance(body,dict) else ''
        if not isinstance(email,str) or not isinstance(code,str) or len(email)>254 or not re.fullmatch(r'\d{6}',code.strip()):
            return jsonify(error='Enter the 6-digit code from the email.'),400
        email=email.strip().lower();code=code.strip()
        source,_=owner(True);now=time.time()
        if not source:
            return jsonify(error='Reload the analyzer before signing in.'),401
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            # A code only works in the browser that asked for it, a few tries per
            # email, and a wrong try is counted before anything else happens.
            failed=db.execute('SELECT COALESCE(SUM(code_attempts),0) FROM email_login_links WHERE email=? AND created>?',(email,now-86400)).fetchone()[0]
            row=db.execute("SELECT hash,source_owner,consent,code_hash,code_attempts FROM email_login_links WHERE email=? AND source_owner=? AND expires>? AND consumed IS NULL AND status='accepted' AND code_hash IS NOT NULL ORDER BY created DESC LIMIT 1",(email,source,now)).fetchone()
            if not row:
                return jsonify(error='This code has expired. Request a new one.'),400
            link_hash,requested_source,consent,code_hash,attempts=row
            if attempts>=5 or failed>=10:
                return jsonify(error='Too many wrong codes. Request a new code, or use the link in the email.'),429
            if not secrets.compare_digest(code_hash,digest(link_hash+':'+code)):
                db.execute('UPDATE email_login_links SET code_attempts=code_attempts+1 WHERE hash=?',(link_hash,))
                db.commit()
                return jsonify(error='That code is not right. Check the latest email and try again.'),400
            return complete_login(db,link_hash,email,requested_source,consent,source,now)

    @app.get('/api/auth/session')
    def session_status():
        who,_=owner(True)
        email=account_email(who) if who else None
        return jsonify(authenticated=bool(email),email=email)

    @app.post('/api/auth/logout')
    def logout_email():
        raw=request.headers.get('Authorization','').removeprefix('Bearer ')
        with connect() as db:db.execute('DELETE FROM email_sessions WHERE hash=?',(digest(raw),))
        return jsonify(logged_out=True)

    @app.post('/api/auth/preferences-link')
    def preferences_link():
        who,_=owner(True);email=account_email(who) if who else None
        if not email:
            return jsonify(error='Sign in to manage email preferences.'),401
        raw=secrets.token_urlsafe(32)
        with connect() as db:
            db.execute('INSERT INTO email_preferences VALUES(?,?,?)',(digest(raw),email,time.time()))
        return jsonify(url='https://adscanvideo.com/email-preferences/#'+raw)

    @app.post('/api/email/unsubscribe')
    def unsubscribe():
        body=request.get_json(silent=True) or {};raw=body.get('token','') if isinstance(body,dict) else ''
        if not isinstance(raw,str) or not re.fullmatch(r'[A-Za-z0-9_-]{40,64}',raw):
            return jsonify(error='Invalid email preferences link.'),400
        with connect() as db:
            row=db.execute('SELECT email FROM email_preferences WHERE hash=?',(digest(raw),)).fetchone()
            if not row:
                return jsonify(error='Invalid email preferences link.'),400
            db.execute('INSERT INTO email_consents VALUES(?,0,NULL,?) ON CONFLICT(email) DO UPDATE SET opted_in=0,updated=excluded.updated',(row[0],time.time()))
        return jsonify(message='You are unsubscribed from marketing emails. Requested report and sign in emails can still be delivered.')

    return {'resolve_token':resolve_token,'resolve_reference':resolve_reference,'account_email':account_email}
