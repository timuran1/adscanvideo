import os,re,time,unittest,hashlib
from unittest.mock import patch,Mock
from test_service import ServiceTests,module,HEADERS,TOKEN

class EmailAuthTests(unittest.TestCase):
    def setUp(self):
        ServiceTests.setUp(self)
        self.tables=('email_accounts','email_login_links','email_sessions','email_owner_aliases','email_preferences','email_consents','report_emails')
        self.clean();self.addCleanup(self.clean)
        patch.dict(os.environ,{'ADSCAN_EMAIL_AUTH_ENABLED':'1','RESEND_API_KEY':'test','RESEND_FROM':'AdScanVideo <reports@mail.adscanvideo.com>'}).start()
        self.sender=patch('email_auth.requests.post',return_value=Mock(json=lambda:{'id':'email-accepted'})).start()
    def clean(self):
        with module._jobs_conn() as db:
            for table in self.tables:db.execute('DELETE FROM '+table)
    def issue(self,consent=False):
        r=self.client.post('/api/auth/email',headers=HEADERS,json={'email':'buyer@example.com','marketing_opt_in':consent});self.assertEqual(r.status_code,202)
        return re.search('/login/#([A-Za-z0-9_-]+)',self.sender.call_args.kwargs['json']['text'])[1]
    def verify(self,token,headers=HEADERS):
        return self.client.post('/api/auth/verify',headers=headers,json={'token':token})
    def test_checkout_requires_verification_not_email_input(self):
        with patch.dict(os.environ,{'STRIPE_BILLING_ENABLED':'1','STRIPE_SECRET_KEY':'test','STRIPE_WEBHOOK_SECRET':'test','STRIPE_PRICE_VIDEO':'price_test','STRIPE_SUBSCRIPTION_ENABLED':'1','STRIPE_PRICE_MONTHLY':'price_month','STRIPE_PORTAL_LOGIN_URL':'https://billing.stripe.com/p/login/test'}):
            self.assertEqual(self.client.post('/api/billing/checkout',headers=HEADERS,json={'offer':'single'}).status_code,401)
            self.assertEqual(self.client.post('/api/billing/subscription/checkout',headers=HEADERS).status_code,401)
            self.issue();self.assertEqual(self.client.post('/api/billing/checkout',headers=HEADERS,json={'offer':'single'}).status_code,401)
    def test_single_use_hashed_token_and_expiry(self):
        t=self.issue();self.assertEqual(self.verify(t).status_code,200);self.assertEqual(self.verify(t).status_code,400)
        with module._jobs_conn() as db:
            self.assertNotEqual(db.execute('SELECT hash FROM email_login_links').fetchone()[0],t);db.execute('UPDATE email_login_links SET created=0,expires=0,consumed=NULL')
        self.assertEqual(self.verify(t).status_code,400)
    def test_same_browser_report_credit_migration_and_retired_key(self):
        r=ServiceTests.post(self);jid=r.json['job_id'];module.jobs[jid].update(status='done',result='stored report');old=hashlib.sha256(TOKEN.encode()).hexdigest()
        with module._jobs_conn() as db:db.execute('INSERT INTO payments VALUES(?,?,?,?)',('cs_test_existing',old,3,time.time()))
        v=self.verify(self.issue());h={'Authorization':'Bearer '+v.json['owner_token']}
        self.assertTrue(v.json['reports_attached']);self.assertEqual(self.client.get('/api/result/'+jid,headers=h).status_code,200);self.assertEqual(self.client.get('/api/result/'+jid,headers=HEADERS).status_code,404)
        self.assertEqual(self.client.get('/api/usage',headers=h).json['paid_credits'],3);self.assertEqual(self.client.get('/api/usage',headers=h).json['free_remaining'],0)
    def test_other_browser_cannot_attach_source_holdings(self):
        r=ServiceTests.post(self);jid=r.json['job_id'];module.jobs[jid].update(status='done',result='private report');v=self.verify(self.issue(),{'Authorization':'Bearer '+'b'*64});h={'Authorization':'Bearer '+v.json['owner_token']}
        self.assertFalse(v.json['reports_attached']);self.assertEqual(self.client.get('/api/result/'+jid,headers=h).status_code,404);self.assertEqual(self.client.get('/api/result/'+jid,headers=HEADERS).status_code,200)
    def test_consent_confirmed_then_durable_unsubscribe(self):
        token=self.issue(consent=True)
        with module._jobs_conn() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM email_consents').fetchone()[0],0)
        v=self.verify(token);h={'Authorization':'Bearer '+v.json['owner_token']}
        with module._jobs_conn() as db:self.assertEqual(db.execute('SELECT opted_in FROM email_consents').fetchone()[0],1)
        t=self.client.post('/api/auth/preferences-link',headers=h).json['url'].split('#')[1];self.client.post('/api/auth/preferences-link',headers=h)
        self.assertEqual(self.client.post('/api/email/unsubscribe',json={'token':t}).status_code,200)
        with module._jobs_conn() as db:self.assertEqual(db.execute('SELECT opted_in FROM email_consents').fetchone()[0],0)
    def test_input_rate_limit_no_premature_signup(self):
        self.assertEqual(self.client.post('/api/auth/email',headers=HEADERS,json={'email':'bad\nemail'}).status_code,400)
        self.issue();self.assertEqual(self.client.post('/api/auth/email',headers=HEADERS,json={'email':'buyer@example.com'}).status_code,429)
        with module._jobs_conn() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM email_accounts').fetchone()[0],0)
    def test_free_verified_watermark_paid_removal(self):
        with patch.dict(os.environ,{'ADSCAN_EXPORT_PAYWALL':'1','ADSCAN_EXPORT_PAYWALL_FROM':'0'}):
            r=ServiceTests.post(self);jid=r.json['job_id'];module.jobs[jid].update(status='done',result='report');self.assertFalse(self.client.get('/api/billing/export/'+jid,headers=HEADERS).json['can_export'])
            v=self.verify(self.issue());h={'Authorization':'Bearer '+v.json['owner_token']};data=self.client.get('/api/billing/export/'+jid,headers=h).json;self.assertTrue(data['can_export']);self.assertTrue(data['watermarked'])
            with module._jobs_conn() as db:db.execute("UPDATE access SET tier='paid' WHERE job=?",(jid,))
            self.assertFalse(self.client.get('/api/billing/export/'+jid,headers=h).json['watermarked'])
    def test_logout_revokes_session_unchecked_consent_off(self):
        v=self.verify(self.issue());h={'Authorization':'Bearer '+v.json['owner_token']};self.assertTrue(self.client.get('/api/auth/session',headers=h).json['authenticated']);self.client.post('/api/auth/logout',headers=h);self.assertFalse(self.client.get('/api/auth/session',headers=h).json['authenticated'])
        with module._jobs_conn() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM email_consents').fetchone()[0],0)
    def test_verified_checkout_and_old_pending_webhook_after_migration(self):
        old=hashlib.sha256(TOKEN.encode()).hexdigest()
        with module._jobs_conn() as db:db.execute('INSERT INTO checkouts(session,owner,created,credits) VALUES(?,?,?,?)',('cs_test_pending',old,time.time(),3))
        verified=self.verify(self.issue());h={'Authorization':'Bearer '+verified.json['owner_token']}
        event={'type':'checkout.session.completed','data':{'object':{'id':'cs_test_pending','client_reference_id':old,'payment_status':'paid','mode':'payment'}}}
        self.assertEqual(ServiceTests.signed_event(self,event).status_code,200)
        self.assertEqual(self.client.get('/api/usage',headers=h).json['paid_credits'],3)
        with patch.dict(os.environ,{'STRIPE_BILLING_ENABLED':'1','STRIPE_SECRET_KEY':'test','STRIPE_WEBHOOK_SECRET':'test','STRIPE_PRICE_VIDEO':'price_test'}):
            self.sender.return_value.json=lambda:{'id':'cs_test_new','url':'https://checkout.stripe.com/test'}
            self.assertEqual(self.client.post('/api/billing/checkout',headers=h,json={'offer':'single'}).status_code,200)
            self.assertEqual(self.sender.call_args.kwargs['data']['customer_email'],'buyer@example.com')
    def test_failed_delivery_and_expired_session(self):
        self.sender.return_value.json=lambda:{}
        self.assertEqual(self.client.post('/api/auth/email',headers=HEADERS,json={'email':'buyer@example.com'}).status_code,502)
        with module._jobs_conn() as db:db.execute('DELETE FROM email_login_links')
        self.sender.return_value.json=lambda:{'id':'email-accepted'}
        v=self.verify(self.issue());h={'Authorization':'Bearer '+v.json['owner_token']}
        with module._jobs_conn() as db:db.execute('UPDATE email_sessions SET expires=0')
        self.assertFalse(self.client.get('/api/auth/session',headers=h).json['authenticated'])
    def test_repeat_login_recovers_account_without_duplicate_signup(self):
        first=self.verify(self.issue());h={'Authorization':'Bearer '+first.json['owner_token']};who=self.client.get('/api/usage',headers=h).json
        with module._jobs_conn() as db:
            account=db.execute('SELECT owner FROM email_accounts').fetchone()[0];db.execute('INSERT INTO payments VALUES(?,?,?,?)',('cs_test_recover',account,2,time.time()));db.execute('UPDATE email_login_links SET created=0')
        other={'Authorization':'Bearer '+'b'*64}
        sent=self.client.post('/api/auth/email',headers=other,json={'email':'buyer@example.com'});self.assertEqual(sent.status_code,202)
        t=re.search('/login/#([A-Za-z0-9_-]+)',self.sender.call_args.kwargs['json']['text'])[1];v=self.verify(t,other)
        self.assertFalse(v.json['new_signup']);self.assertEqual(self.client.get('/api/usage',headers={'Authorization':'Bearer '+v.json['owner_token']}).json['paid_credits'],2)
    def test_switching_email_does_not_move_an_existing_account(self):
        first=self.verify(self.issue());h={'Authorization':'Bearer '+first.json['owner_token']}
        with module._jobs_conn() as db:
            who=db.execute('SELECT owner FROM email_accounts').fetchone()[0];db.execute('INSERT INTO payments VALUES(?,?,?,?)',('cs_test_stay',who,2,time.time()));db.execute('UPDATE email_login_links SET created=0')
        self.assertEqual(self.client.post('/api/auth/email',headers=h,json={'email':'other@example.com'}).status_code,202)
        t=re.search('/login/#([A-Za-z0-9_-]+)',self.sender.call_args.kwargs['json']['text'])[1];v=self.verify(t,h)
        self.assertFalse(v.json['reports_attached']);self.assertEqual(self.client.get('/api/usage',headers={'Authorization':'Bearer '+v.json['owner_token']}).json['paid_credits'],0);self.assertEqual(self.client.get('/api/usage',headers=h).json['paid_credits'],2)

class SignedInFreeReportsTests(unittest.TestCase):
    client=None
    setUp_base=EmailAuthTests.setUp;clean=EmailAuthTests.clean;issue=EmailAuthTests.issue;verify=EmailAuthTests.verify
    finish=ServiceTests.finish;age_access=ServiceTests.age_access
    def setUp(self):
        self.setUp_base()
        patcher=patch.dict(os.environ,{'ADSCAN_FREE_POLICY':'sample'});patcher.start();self.addCleanup(patcher.stop)
    def sign_in(self,headers=HEADERS):
        v=self.verify(self.issue(),headers);self.assertEqual(v.status_code,200)
        return {'Authorization':'Bearer '+v.json['owner_token']}
    def run_free(self,h,status='done'):
        r=ServiceTests.post(self,h);self.assertEqual(r.status_code,202);self.finish(r,status);return r
    def usage(self,h):
        u=self.client.get('/api/usage',headers=h).json
        return u['free_remaining'],u['free_limit']
    def test_anonymous_visitor_keeps_one_sample_and_is_offered_sign_in(self):
        self.assertEqual(self.usage(HEADERS),(1,1))
        self.run_free(HEADERS)
        blocked=ServiceTests.post(self)
        self.assertEqual(blocked.status_code,402)
        self.assertIn('Sign in with email for 3 free reports a month',blocked.json['error'])
        self.assertEqual((blocked.json['signed_in_free_per_month'],blocked.json['reset_at']),(3,None))
    def test_sample_used_before_sign_in_counts_as_one_of_three(self):
        self.run_free(HEADERS)
        h=self.sign_in()
        self.assertEqual(self.usage(h),(2,3))
        self.run_free(h);self.run_free(h)
        blocked=ServiceTests.post(self,h)
        self.assertEqual(blocked.status_code,402)
        self.assertIn('3 free reports for this month',blocked.json['error'])
        self.assertNotIn('Sign in',blocked.json['error'])
        self.assertGreater(blocked.json['reset_at'],time.time())
        with module._jobs_conn() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM access WHERE tier='free'").fetchone()[0],3)
    def test_new_month_restores_three(self):
        h=self.sign_in()
        for _ in range(3):self.run_free(h)
        self.assertEqual(self.usage(h),(0,3))
        self.age_access(32)
        self.assertEqual(self.usage(h),(3,3))
    def test_failed_report_is_returned(self):
        h=self.sign_in()
        self.run_free(h);self.run_free(h);self.run_free(h,'error')
        self.assertEqual(self.usage(h),(1,3))
    def test_network_match_does_not_use_up_a_signed_in_account(self):
        self.run_free({'Authorization':'Bearer '+'b'*64})
        self.assertEqual(self.usage(HEADERS),(0,1))
        h=self.sign_in()
        self.assertEqual(self.usage(h),(3,3))
    def test_free_reports_are_used_before_paid_analyses(self):
        h=self.sign_in()
        with module._jobs_conn() as db:
            who=db.execute('SELECT owner FROM email_accounts').fetchone()[0];db.execute('INSERT INTO payments VALUES(?,?,?,?)',('cs_test_free_first',who,1,time.time()))
        for _ in range(3):self.run_free(h)
        u=self.client.get('/api/usage',headers=h).json
        self.assertEqual((u['free_remaining'],u['paid_credits'],u['paid_analyses']),(0,1,10))
        self.run_free(h)
        self.assertEqual(self.client.get('/api/usage',headers=h).json['paid_analyses'],9)
    def test_setting_restores_single_sample(self):
        with patch.dict(os.environ,{'ADSCAN_SIGNED_IN_FREE_PER_MONTH':'1'}):
            h=self.sign_in()
            self.run_free(h)
            blocked=ServiceTests.post(self,h)
            self.assertEqual(blocked.status_code,402)
            self.assertNotIn('Sign in',blocked.json['error'])
            self.assertEqual(blocked.json['signed_in_free_per_month'],0)
    def test_daily_policy_is_unchanged(self):
        with patch.dict(os.environ,{'ADSCAN_FREE_POLICY':'daily'}):
            h=self.sign_in()
            self.assertEqual(self.usage(h),(1,1))

class EmailCodeTests(unittest.TestCase):
    setUp=EmailAuthTests.setUp;clean=EmailAuthTests.clean;issue=EmailAuthTests.issue
    def sent_code(self):
        payload=self.sender.call_args.kwargs['json']
        code=re.search(r'sign in code: (\d{6})',payload['text'])[1]
        self.assertTrue(payload['subject'].startswith(code));self.assertIn(code,payload['html'])
        return code
    def enter(self,code,headers=HEADERS,email='buyer@example.com'):
        return self.client.post('/api/auth/code',headers=headers,json={'email':email,'code':code})
    def wrong(self,code):
        return f'{(int(code)+1)%10**6:06d}'
    def test_code_signs_in_and_attaches_this_browsers_report(self):
        r=ServiceTests.post(self);jid=r.json['job_id'];module.jobs[jid].update(status='done',result='stored report')
        self.issue();code=self.sent_code()
        v=self.enter(code);self.assertEqual(v.status_code,200)
        h={'Authorization':'Bearer '+v.json['owner_token']}
        self.assertTrue(v.json['reports_attached']);self.assertTrue(v.json['new_signup'])
        self.assertEqual(self.client.get('/api/result/'+jid,headers=h).status_code,200)
        self.assertTrue(self.client.get('/api/usage',headers=h).json['authenticated'])
    def test_code_and_link_are_one_single_use_sign_in(self):
        token=self.issue();code=self.sent_code()
        v=self.enter(code);self.assertEqual(v.status_code,200)
        h={'Authorization':'Bearer '+v.json['owner_token']}
        self.assertEqual(self.enter(code).status_code,401)  # the anonymous key is retired
        self.assertEqual(self.enter(code,h).status_code,400)
        self.assertEqual(self.client.post('/api/auth/verify',headers=h,json={'token':token}).status_code,400)
    def test_code_only_works_in_the_browser_that_asked(self):
        self.issue();code=self.sent_code()
        self.assertEqual(self.enter(code,{'Authorization':'Bearer '+'b'*64}).status_code,400)
        self.assertEqual(self.enter(code,email='other@example.com').status_code,400)
        self.assertEqual(self.enter(code).status_code,200)
    def test_wrong_codes_are_limited_then_the_link_still_works(self):
        token=self.issue();code=self.sent_code()
        for _ in range(5):self.assertEqual(self.enter(self.wrong(code)).status_code,400)
        self.assertEqual(self.enter(code).status_code,429)
        self.assertEqual(self.client.post('/api/auth/verify',headers=HEADERS,json={'token':token}).status_code,200)
    def test_expired_code_and_bad_input_are_refused(self):
        self.issue();code=self.sent_code()
        for bad in ('12345','1234567','abcdef','',None,123456):self.assertEqual(self.enter(bad).status_code,400)
        with module._jobs_conn() as db:db.execute('UPDATE email_login_links SET expires=0')
        self.assertEqual(self.enter(code).status_code,400)
        with module._jobs_conn() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM email_accounts').fetchone()[0],0)
            self.assertNotIn(code,str(db.execute('SELECT * FROM email_login_links').fetchall()))
    def test_daily_wrong_code_limit_across_requests(self):
        self.issue();code=self.sent_code()
        for _ in range(5):self.enter(self.wrong(code))
        with module._jobs_conn() as db:db.execute('UPDATE email_login_links SET created=created-120')
        self.issue();code=self.sent_code()
        for _ in range(5):self.assertEqual(self.enter(self.wrong(code)).status_code,400)
        with module._jobs_conn() as db:db.execute('UPDATE email_login_links SET created=created-120')
        self.issue();code=self.sent_code()
        self.assertEqual(self.enter(code).status_code,429)
