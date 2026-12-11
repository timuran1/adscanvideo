import concurrent.futures
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import tempfile
import shutil
import time
import unittest
from unittest.mock import patch, Mock

TEMP = tempfile.TemporaryDirectory()
os.environ.update(ADSCAN_TESTING='1', ADSCAN_DATA_DIR=TEMP.name, ADSCAN_QUOTA_SECRET='test-only-secret', ADSCAN_ADMIN_TOKEN='test-admin-token')
import app as module
import download as downloader
from network_guard import validate_url, public_addresses

TOKEN = 'a'*64
HEADERS = {'Authorization': 'Bearer '+TOKEN}

class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.client = module.app.test_client()
        with module._jobs_conn() as db:
            for table in ('jobs','access','payments','checkouts','subscription_periods','subscriptions','subscription_checkouts','export_unlocks'):
                db.execute('DELETE FROM '+table)
        self.thread = patch('service.start_worker').start()
        self.validation = patch('service.validate_url', side_effect=lambda url: url).start()
        self.addCleanup(patch.stopall)
        created = []
        original_mkdtemp = tempfile.mkdtemp
        def tracked_mkdtemp(*args, **kwargs):
            directory = original_mkdtemp(*args, **kwargs)
            created.append(directory)
            return directory
        patch('service.tempfile.mkdtemp', side_effect=tracked_mkdtemp).start()
        self.addCleanup(lambda: [shutil.rmtree(p, ignore_errors=True) for p in created])

    def post(self, headers=HEADERS, **kwargs):
        return self.client.post('/api/analyze', json={'url':'https://example.com/video.mp4','mode':'summary'}, headers=headers, **kwargs)

    def finish(self, response, status='done'):
        module.jobs[response.json['job_id']].update(status=status)

    def signed_event(self, event, secret='whsec_test'):
        raw=json.dumps(event).encode(); stamp=str(int(time.time()))
        sig=hmac.new(secret.encode(),stamp.encode()+b'.'+raw,hashlib.sha256).hexdigest()
        with patch.dict(os.environ,{'STRIPE_WEBHOOK_SECRET':secret}):
            return self.client.post('/api/billing/webhook',data=raw,headers={'Stripe-Signature':f't={stamp},v1={sig}'})

    def test_usage_starts_at_one(self):
        self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['free_remaining'],1)

    def test_second_request_requires_payment(self):
        first=self.post(); self.assertEqual(first.status_code,202); self.finish(first)
        self.assertEqual(self.post().status_code,402)

    def test_new_browser_same_ip_cannot_bypass(self):
        first=self.post(); self.finish(first)
        self.assertEqual(self.post({'Authorization':'Bearer '+'b'*64}).status_code,402)

    def test_same_owner_new_ip_cannot_bypass(self):
        first=self.post(); self.finish(first)
        self.assertEqual(self.post(environ_overrides={'REMOTE_ADDR':'8.8.8.8'}).status_code,402)

    def test_forwarded_header_does_not_bypass(self):
        first=self.post(environ_overrides={'REMOTE_ADDR':'8.8.8.8'}); self.finish(first)
        self.assertEqual(self.post({**HEADERS,'X-Real-IP':'1.1.1.1'},environ_overrides={'REMOTE_ADDR':'8.8.8.8'}).status_code,402)

    def test_failed_job_restores_quota(self):
        first=self.post(); self.finish(first,'error')
        self.assertEqual(self.post().status_code,202)

    def test_daily_reset(self):
        first=self.post(); self.finish(first)
        with module._jobs_conn() as db: db.execute("UPDATE access SET day='2000-01-01'")
        self.assertEqual(self.post().status_code,202)

    def sample_policy(self, **extra):
        patcher = patch.dict(os.environ, {'ADSCAN_FREE_POLICY': 'sample', **extra})
        patcher.start(); self.addCleanup(patcher.stop)

    def age_access(self, days):
        with module._jobs_conn() as db:
            db.execute("UPDATE access SET day='2000-01-01', created=?", (time.time()-days*86400,))

    def test_default_policy_is_daily(self):
        usage=self.client.get('/api/usage',headers=HEADERS).json
        self.assertEqual(usage['free_policy'],'daily')
        self.assertIsInstance(usage['reset_at'],int)

    def test_sample_policy_has_no_daily_reset(self):
        self.sample_policy()
        first=self.post(); self.finish(first)
        self.age_access(400)
        blocked=self.post()
        self.assertEqual(blocked.status_code,402)
        self.assertNotIn('today',blocked.json['error'])
        self.assertNotIn('daily',blocked.json['error'])
        usage=self.client.get('/api/usage',headers=HEADERS).json
        self.assertEqual((usage['free_remaining'],usage['free_policy'],usage['reset_at']),(0,'sample',None))

    def test_sample_policy_blocks_new_browser_on_recent_network(self):
        self.sample_policy()
        first=self.post(); self.finish(first)
        self.age_access(29)
        blocked=self.post({'Authorization':'Bearer '+'b'*64})
        self.assertEqual(blocked.status_code,402)
        self.assertIn('on this network',blocked.get_json()['error'])
        self.assertNotIn('first report',blocked.get_json()['error'])
        own=self.post()
        self.assertEqual(own.status_code,402)
        self.assertIn('Your first report is still available',own.get_json()['error'])

    def test_sample_policy_network_recovers_after_30_days(self):
        self.sample_policy()
        first=self.post(); self.finish(first)
        self.age_access(31)
        self.assertEqual(self.post({'Authorization':'Bearer '+'b'*64}).status_code,202)
        self.assertEqual(self.post().status_code,402)

    def test_sample_policy_same_owner_new_ip_cannot_bypass(self):
        self.sample_policy()
        first=self.post(); self.finish(first)
        self.assertEqual(self.post(environ_overrides={'REMOTE_ADDR':'8.8.8.8'}).status_code,402)

    def test_sample_policy_failed_job_restores_sample(self):
        self.sample_policy()
        first=self.post(); self.finish(first,'error')
        self.assertEqual(self.post().status_code,202)

    def test_sample_policy_cutover_ignores_earlier_free_use(self):
        first=self.post(); self.finish(first)
        self.age_access(2)
        self.sample_policy(ADSCAN_SAMPLE_SINCE=str(time.time()-86400))
        second=self.post(); self.assertEqual(second.status_code,202); self.finish(second)
        self.assertEqual(self.post().status_code,402)

    def test_sample_policy_paid_credit_still_admits(self):
        self.sample_policy()
        first=self.post(); self.finish(first)
        with module._jobs_conn() as db:
            who=db.execute('SELECT owner FROM access').fetchone()[0]
            db.execute('INSERT INTO payments(session,owner,credits,created) VALUES(?,?,?,?)',('cs_sample',who,1,time.time()))
        self.assertEqual(self.post().status_code,202)

    def test_private_results(self):
        first=self.post(); jid=first.json['job_id']; self.finish(first)
        self.assertEqual(len(jid),32)
        for endpoint in ('status','result'):
            self.assertEqual(self.client.get(f'/api/{endpoint}/{jid}',headers=HEADERS).status_code,200)
            self.assertEqual(self.client.get(f'/api/{endpoint}/{jid}').status_code,404)
            self.assertEqual(self.client.get(f'/api/{endpoint}/{jid}',headers={'Authorization':'Bearer '+'b'*64}).status_code,404)

    def test_old_frontend_can_poll_its_new_job(self):
        response=self.post({}); self.assertEqual(response.status_code,202)
        jid=response.json['job_id']
        self.assertEqual(len(jid),32)
        self.assertEqual(self.client.get('/api/status/'+jid).status_code,200)
        self.finish(response)
        self.assertEqual(self.post({}).status_code,402)

    def test_admin_is_protected(self):
        self.assertEqual(self.client.post('/api/recover',json={'recover':'1'}).status_code,403)
        self.assertEqual(self.client.get('/api/reap').status_code,403)
        self.assertEqual(self.client.get('/admin').status_code,403)

    def test_admin_dashboard_returns_privacy_safe_metrics(self):
        first=self.post({**HEADERS,'CF-IPCountry':'US'}); self.finish(first)
        self.assertEqual(self.client.get('/api/admin/dashboard').status_code,403)
        response=self.client.get('/api/admin/dashboard',headers={'Authorization':'Bearer test-admin-token'})
        self.assertEqual(response.status_code,200)
        data=response.json
        self.assertEqual(data['overview']['total'],1)
        self.assertEqual(data['overview']['completed'],1)
        self.assertEqual(data['revenue']['free_jobs'],1)
        self.assertEqual(data['inputs'][0]['input_method'],'url')
        self.assertEqual(data['recent'][0]['country'],'US')
        self.assertEqual(data['recent'][0]['input_method'],'url')
        self.assertNotIn('title',data['recent'][0])
        self.assertNotIn('source',data['recent'][0])
        self.assertNotIn('result',data['recent'][0])
        self.assertNotIn('error',data['recent'][0])

    def test_global_capacity(self):
        self.post()
        response=self.post({'Authorization':'Bearer '+'b'*64},environ_overrides={'REMOTE_ADDR':'8.8.4.4'})
        self.assertEqual(response.status_code,503)
        self.assertEqual(response.json['code'],'busy')
        with module._jobs_conn() as db: self.assertEqual(db.execute('SELECT COUNT(*) FROM access').fetchone()[0],1)

    def test_concurrent_admission_atomic(self):
        def submit(_):
            with module.app.test_client() as client:
                return client.post('/api/analyze',json={'url':'https://example.com/v.mp4'},headers=HEADERS).status_code
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            codes=list(pool.map(submit,range(5)))
        self.assertEqual(codes.count(202),1)
        self.assertEqual(codes.count(402),4)

    def test_invalid_requests(self):
        for body in ([],None,{'url':5},{'url':'x','mode':[]},{'url':'x','question':5}):
            self.assertEqual(self.client.post('/api/analyze',json=body).status_code,400)

    def test_upload_filename_is_not_a_path(self):
        with patch('service.tempfile.mkdtemp',return_value=TEMP.name), patch('service.start_worker') as thread:
            response=self.client.post('/api/analyze-upload',data={'file':(io.BytesIO(b'video'),'../../escape.mp4')},headers=HEADERS)
            self.assertEqual(response.status_code,202)
            payload=thread.call_args.args[1]
            self.assertEqual(payload['url'],str(Path(TEMP.name)/'upload.mp4'))
            self.assertTrue(Path(payload['url']).exists())

    def test_empty_and_invalid_upload(self):
        for filename,content in [('bad.exe',b'x'),('video.mp4',b'')]:
            self.assertEqual(self.client.post('/api/analyze-upload',data={'file':(io.BytesIO(content),filename)},headers=HEADERS).status_code,400)

    def test_billing_disabled_without_keys(self):
        with patch.dict(os.environ,{'STRIPE_SECRET_KEY':'','STRIPE_WEBHOOK_SECRET':''}):
            self.assertEqual(self.client.post('/api/billing/checkout',headers=HEADERS).status_code,503)

    def test_billing_requires_explicit_launch_flag(self):
        with patch.dict(os.environ,{'STRIPE_BILLING_ENABLED':'0','STRIPE_SECRET_KEY':'sk_test_placeholder','STRIPE_WEBHOOK_SECRET':'whsec_placeholder','STRIPE_PRICE_VIDEO':'price_test'}):
            self.assertEqual(self.client.post('/api/billing/checkout',headers=HEADERS).status_code,503)

    def test_checkout_uses_server_price_and_managed_payments(self):
        price='price_1UKfLtAuDBUbq28jU41dTSsU'
        mock_response=Mock()
        mock_response.json.return_value={'id':'cs_sandbox_test','url':'https://checkout.stripe.com/test'}
        with patch.dict(os.environ,{'STRIPE_BILLING_ENABLED':'1','STRIPE_SECRET_KEY':'sk_test_placeholder','STRIPE_WEBHOOK_SECRET':'whsec_placeholder','STRIPE_PRICE_VIDEO':price}), \
             patch('service.requests.post',return_value=mock_response) as stripe_post:
            response=self.client.post('/api/billing/checkout',json={'price':'price_attacker','quantity':99},headers=HEADERS)
        self.assertEqual(response.status_code,200)
        payload=stripe_post.call_args.kwargs['data']
        self.assertEqual(payload['line_items[0][price]'],price)
        self.assertEqual(payload['line_items[0][quantity]'],'1')
        self.assertEqual(payload['managed_payments[enabled]'],'true')
        self.assertIn('session_id={CHECKOUT_SESSION_ID}',payload['success_url'])
        self.assertEqual(stripe_post.call_args.kwargs['headers']['Stripe-Version'],'2025-03-31.basil')
        with module._jobs_conn() as db:
            self.assertIsNotNone(db.execute('SELECT owner FROM checkouts WHERE session=?',('cs_sandbox_test',)).fetchone())

    def test_credit_checkout_allows_guest_but_monthly_still_requires_sign_in(self):
        mock_response=Mock()
        mock_response.json.return_value={'id':'cs_guest_test','url':'https://checkout.stripe.com/guest'}
        env={'STRIPE_BILLING_ENABLED':'1','STRIPE_SECRET_KEY':'sk_test_placeholder','STRIPE_WEBHOOK_SECRET':'whsec_placeholder','STRIPE_PRICE_VIDEO':'price_test',
             'STRIPE_SUBSCRIPTION_ENABLED':'1','STRIPE_PRICE_MONTHLY':'price_monthlytest','STRIPE_PORTAL_LOGIN_URL':'https://billing.stripe.com/p/login/testportal',
             'ADSCAN_EMAIL_AUTH_ENABLED':'1','RESEND_API_KEY':'re_placeholder','RESEND_FROM':'test@example.com'}
        with patch.dict(os.environ,env), patch('service.requests.post',return_value=mock_response) as stripe_post:
            blocked=self.client.post('/api/billing/checkout',json={'offer':'single'},headers=HEADERS)
            self.assertEqual(blocked.status_code,401)
            self.assertEqual(blocked.json['code'],'email_login_required')
            self.assertEqual(self.client.post('/api/billing/checkout',json={'offer':'single','guest':'yes'},headers=HEADERS).status_code,401)
            stripe_post.assert_not_called()
            guest=self.client.post('/api/billing/checkout',json={'offer':'single','guest':True},headers=HEADERS)
            self.assertEqual(guest.status_code,200)
            payload=stripe_post.call_args.kwargs['data']
            self.assertNotIn('customer_email',payload)
            self.assertEqual(payload['line_items[0][price]'],'price_test')
            self.assertEqual(payload['metadata[owner]'],payload['client_reference_id'])
            monthly=self.client.post('/api/billing/subscription/checkout',json={'guest':True},headers=HEADERS)
            self.assertEqual(monthly.status_code,401)
            self.assertEqual(monthly.json['code'],'email_login_required')

    def test_guest_buyer_gets_paid_analysis_and_clean_exports(self):
        mock_response=Mock(); mock_response.json.return_value={'id':'cs_guest_paid','url':'https://checkout.stripe.com/guest'}
        env={'STRIPE_BILLING_ENABLED':'1','STRIPE_SECRET_KEY':'sk_test_placeholder','STRIPE_WEBHOOK_SECRET':'whsec_test','STRIPE_PRICE_VIDEO':'price_test',
             'ADSCAN_EMAIL_AUTH_ENABLED':'1','RESEND_API_KEY':'re_placeholder','RESEND_FROM':'test@example.com',
             'ADSCAN_EXPORT_PAYWALL':'1','ADSCAN_EXPORT_PAYWALL_FROM':'0'}
        with patch.dict(os.environ,env), patch('service.requests.post',return_value=mock_response):
            free=self.post(); self.finish(free)
            self.assertEqual(self.post().status_code,402)
            self.assertEqual(self.client.post('/api/billing/checkout',json={'offer':'single','guest':True},headers=HEADERS).status_code,200)
            who=hashlib.sha256(TOKEN.encode()).hexdigest()
            event={'type':'checkout.session.completed','data':{'object':{'id':'cs_guest_paid','payment_status':'paid','mode':'payment','client_reference_id':who,'amount_total':399,'currency':'usd'}}}
            self.assertEqual(self.signed_event(event).status_code,200)
            usage=self.client.get('/api/usage',headers=HEADERS).json
            self.assertEqual(usage['paid_credits'],1)
            self.assertFalse(usage['authenticated'])
            paid=self.post(); self.assertEqual(paid.status_code,202); self.finish(paid)
            export=self.client.get('/api/billing/export/'+paid.json['job_id'],headers=HEADERS).json
            self.assertTrue(export['unlocked']); self.assertFalse(export['watermarked'])
            usage=self.client.get('/api/usage',headers=HEADERS).json
            self.assertEqual((usage['paid_credits'],usage['paid_analyses']),(0,9))

    def test_checkout_status_requires_owner_and_signed_webhook(self):
        who=hashlib.sha256(TOKEN.encode()).hexdigest()
        session='cs_test_12345'
        with module._jobs_conn() as db:
            db.execute('INSERT INTO checkouts(session,owner,created) VALUES(?,?,?)',(session,who,time.time()))
        path='/api/billing/checkout/'+session
        self.assertEqual(self.client.get(path).status_code,404)
        self.assertEqual(self.client.get(path,headers={'Authorization':'Bearer '+'b'*64}).status_code,404)
        self.assertEqual(self.client.get('/api/billing/checkout/cs_test_unknown',headers=HEADERS).status_code,404)
        self.assertEqual(self.client.get(path,headers=HEADERS).json['status'],'pending')
        with module._jobs_conn() as db:
            db.execute('INSERT INTO payments VALUES(?,?,?,?)',(session,who,1,time.time()))
        self.assertEqual(self.client.get(path,headers=HEADERS).json['status'],'paid')

    def test_webhook_signature_and_idempotency(self):
        who=hashlib.sha256(TOKEN.encode()).hexdigest()
        with module._jobs_conn() as db: db.execute('INSERT INTO checkouts(session,owner,created) VALUES(?,?,?)',('cs_test',who,time.time()))
        event={'type':'checkout.session.completed','data':{'object':{'id':'cs_test','payment_status':'paid','mode':'payment','client_reference_id':who,'amount_total':399,'currency':'usd'}}}
        raw=json.dumps(event).encode(); stamp=str(int(time.time())); secret='whsec_test'
        sig=hmac.new(secret.encode(),stamp.encode()+b'.'+raw,hashlib.sha256).hexdigest()
        with patch.dict(os.environ,{'STRIPE_WEBHOOK_SECRET':secret}):
            self.assertEqual(self.client.post('/api/billing/webhook',data=raw).status_code,400)
            for _ in range(2):
                r=self.client.post('/api/billing/webhook',data=raw,headers={'Stripe-Signature':f't={stamp},v1={sig}'})
                self.assertEqual(r.status_code,200)
        self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['paid_credits'],1)
        first=self.post(); self.finish(first)
        # One credit covers ten paid analyses after the free one.
        for _ in range(10):
            paid=self.post(); self.assertEqual(paid.status_code,202); self.finish(paid)
        self.assertEqual(self.post().status_code,402)

    def usage(self):
        return self.client.get('/api/usage',headers=HEADERS).json

    def pay(self, credits=1):
        who=hashlib.sha256(TOKEN.encode()).hexdigest()
        with module._jobs_conn() as db: db.execute('INSERT INTO payments VALUES(?,?,?,?)',('cs_'+os.urandom(6).hex(),who,credits,time.time()))

    def test_one_credit_opens_a_pack_of_ten_analyses(self):
        free=self.post(); self.finish(free)
        self.pay()
        u=self.usage(); self.assertEqual((u['paid_credits'],u['paid_analyses'],u['analyses_per_credit']),(1,10,10))
        first=self.post(); self.finish(first)
        u=self.usage(); self.assertEqual((u['paid_credits'],u['paid_analyses']),(0,9))
        for _ in range(9):
            r=self.post(); self.assertEqual(r.status_code,202); self.finish(r)
        u=self.usage(); self.assertEqual((u['paid_credits'],u['paid_analyses']),(0,0))
        blocked=self.post()
        self.assertEqual((blocked.status_code,blocked.json['code']),(402,'payment_required'))
        self.assertIn('One AI Credit covers 10 analyses',blocked.json['error'])

    def test_failed_analysis_returns_to_the_pack_across_a_credit_boundary(self):
        free=self.post(); self.finish(free)
        self.pay(2)
        for _ in range(10):
            r=self.post(); self.finish(r)
        u=self.usage(); self.assertEqual((u['paid_credits'],u['paid_analyses']),(1,10))
        eleventh=self.post()
        u=self.usage(); self.assertEqual((u['paid_credits'],u['paid_analyses']),(0,9))
        self.finish(eleventh,'error')
        u=self.usage(); self.assertEqual((u['paid_credits'],u['paid_analyses']),(1,10))

    def test_analyses_per_credit_setting_restores_one_per_credit(self):
        with patch.dict(os.environ,{'ADSCAN_ANALYSES_PER_CREDIT':'1'}):
            free=self.post(); self.finish(free)
            self.pay()
            self.assertEqual(self.usage()['paid_analyses'],1)
            r=self.post(); self.finish(r)
            blocked=self.post()
            self.assertEqual(blocked.status_code,402)
            self.assertIn('Buy an AI Credit to analyze another video',blocked.json['error'])

    def test_unpaid_webhook_does_not_grant_credit(self):
        event={'type':'checkout.session.completed','data':{'object':{'id':'x','payment_status':'unpaid','mode':'payment'}}}
        raw=json.dumps(event).encode(); stamp=str(int(time.time()))
        sig=hmac.new(b'test',stamp.encode()+b'.'+raw,hashlib.sha256).hexdigest()
        with patch.dict(os.environ,{'STRIPE_WEBHOOK_SECRET':'test'}):
            self.assertEqual(self.client.post('/api/billing/webhook',data=raw,headers={'Stripe-Signature':f't={stamp},v1={sig}'}).status_code,200)
        self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['paid_credits'],0)

    def test_taxed_or_converted_paid_checkout_grants_one_credit(self):
        who=hashlib.sha256(TOKEN.encode()).hexdigest()
        with module._jobs_conn() as db: db.execute('INSERT INTO checkouts(session,owner,created) VALUES(?,?,?)',('cs_taxed',who,time.time()))
        event={'type':'checkout.session.completed','data':{'object':{'id':'cs_taxed','payment_status':'paid','mode':'payment','client_reference_id':who,'amount_total':450,'currency':'eur'}}}
        raw=json.dumps(event).encode(); stamp=str(int(time.time())); secret='whsec_test'
        sig=hmac.new(secret.encode(),stamp.encode()+b'.'+raw,hashlib.sha256).hexdigest()
        with patch.dict(os.environ,{'STRIPE_WEBHOOK_SECRET':secret}):
            response=self.client.post('/api/billing/webhook',data=raw,headers={'Stripe-Signature':f't={stamp},v1={sig}'})
        self.assertEqual(response.status_code,200)
        self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['paid_credits'],1)

    def test_bundles_use_server_price_and_grant_exactly_once(self):
        who=hashlib.sha256(TOKEN.encode()).hexdigest()
        env={'STRIPE_BILLING_ENABLED':'1','STRIPE_SECRET_KEY':'sk_test','STRIPE_WEBHOOK_SECRET':'whsec_test','STRIPE_PRICE_VIDEO':'price_single','STRIPE_PRICE_PACK3':'price_pack3','STRIPE_PRICE_PACK5':'price_pack5'}
        with patch.dict(os.environ,env):
            for offer,credits in [('pack3',3),('pack5',5)]:
                response=Mock(); response.json.return_value={'id':'cs_'+offer,'url':'https://checkout.stripe.com/test'}
                with patch('service.requests.post',return_value=response) as post:
                    r=self.client.post('/api/billing/checkout',json={'offer':offer,'price':'price_attack','credits':99},headers=HEADERS)
                self.assertEqual(r.status_code,200)
                self.assertEqual(post.call_args.kwargs['data']['line_items[0][price]'],'price_'+offer)
                self.assertEqual(post.call_args.kwargs['data']['line_items[0][quantity]'],'1')
                event={'type':'checkout.session.completed','data':{'object':{'id':'cs_'+offer,'mode':'payment','payment_status':'paid','client_reference_id':who}}}
                for _ in range(2): self.assertEqual(self.signed_event(event).status_code,200)
                with module._jobs_conn() as db:
                    self.assertEqual(db.execute('SELECT credits FROM payments WHERE session=?',('cs_'+offer,)).fetchone()[0],credits)
            for bad in [{'offer':'bogus'},{'offer':[]},['pack3']]:
                self.assertEqual(self.client.post('/api/billing/checkout',json=bad,headers=HEADERS).status_code,400)
        self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['paid_credits'],8)

    def test_export_unlock_ownership_credit_and_idempotency(self):
        with patch.dict(os.environ,{'ADSCAN_EXPORT_PAYWALL':'1','ADSCAN_EXPORT_PAYWALL_FROM':'0'}):
            r=self.post(); jid=r.json['job_id']; path='/api/billing/export/'+jid
            self.assertEqual(self.client.post(path+'/unlock',headers=HEADERS).status_code,409)
            self.finish(r)
            self.assertFalse(self.client.get(path,headers=HEADERS).json['unlocked'])
            self.assertEqual(self.client.post(path+'/unlock',headers=HEADERS).status_code,402)
            self.assertEqual(self.client.post(path+'/unlock',headers={'Authorization':'Bearer '+'b'*64}).status_code,404)
            who=hashlib.sha256(TOKEN.encode()).hexdigest()
            with module._jobs_conn() as db: db.execute('INSERT INTO payments VALUES(?,?,?,?)',('cs_bundle',who,3,time.time()))
            for _ in range(2): self.assertTrue(self.client.post(path+'/unlock',headers=HEADERS).json['unlocked'])
            # The unlock took one analysis from a pack of ten, once.
            usage=self.client.get('/api/usage',headers=HEADERS).json
            self.assertEqual((usage['paid_credits'],usage['paid_analyses']),(2,29))
            self.assertTrue(self.client.get(path,headers=HEADERS).json['unlocked'])
            self.assertEqual(self.thread.call_count,1) # Unlock never starts an AI job.
            paid=self.post(); self.finish(paid)
            self.assertTrue(self.client.get('/api/billing/export/'+paid.json['job_id'],headers=HEADERS).json['unlocked'])
            usage=self.client.get('/api/usage',headers=HEADERS).json
            self.assertEqual((usage['paid_credits'],usage['paid_analyses']),(2,28))

    def test_old_free_report_keeps_exports(self):
        r=self.post(); self.finish(r)
        with patch.dict(os.environ,{'ADSCAN_EXPORT_PAYWALL':'1','ADSCAN_EXPORT_PAYWALL_FROM':str(time.time()+1)}):
            path='/api/billing/export/'+r.json['job_id']
            self.assertTrue(self.client.get(path,headers=HEADERS).json['unlocked'])
            self.assertTrue(self.client.post(path+'/unlock',headers=HEADERS).json['unlocked'])
            with module._jobs_conn() as db: self.assertEqual(db.execute('SELECT COUNT(*) FROM export_unlocks').fetchone()[0],0)

    def test_monthly_export_unlock_counts_once_and_survives_expiry(self):
        r=self.post(); self.finish(r); jid=r.json['job_id']
        who=hashlib.sha256(TOKEN.encode()).hexdigest(); now=time.time()
        with module._jobs_conn() as db:
            db.execute('INSERT INTO subscription_periods VALUES(?,?,?,?,?,?,?)',('in_export','sub_export',who,now-1,now+86400,20,now))
        with patch.dict(os.environ,{'ADSCAN_EXPORT_PAYWALL':'1','ADSCAN_EXPORT_PAYWALL_FROM':'0'}):
            path='/api/billing/export/'+jid
            for _ in range(2): self.assertTrue(self.client.post(path+'/unlock',headers=HEADERS).json['unlocked'])
            self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['monthly_remaining'],19)
            with module._jobs_conn() as db: db.execute('UPDATE subscription_periods SET ends=?',(now-1,))
            self.assertTrue(self.client.get(path,headers=HEADERS).json['unlocked'])
            self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['monthly_remaining'],0)

    def test_monthly_checkout_is_gated_and_uses_server_price(self):
        self.assertEqual(self.client.post('/api/billing/subscription/checkout',headers=HEADERS).status_code,503)
        price='price_monthlytest'
        portal='https://billing.stripe.com/p/login/testportal'
        mock_response=Mock(); mock_response.json.return_value={'id':'cs_test_monthly','url':'https://checkout.stripe.com/test-monthly'}
        env={'STRIPE_BILLING_ENABLED':'1','STRIPE_SUBSCRIPTION_ENABLED':'1','STRIPE_SECRET_KEY':'sk_test_placeholder',
             'STRIPE_WEBHOOK_SECRET':'whsec_placeholder','STRIPE_PRICE_VIDEO':'price_single',
             'STRIPE_PRICE_MONTHLY':price,'STRIPE_PORTAL_LOGIN_URL':portal}
        with patch.dict(os.environ,env), patch('service.requests.post',return_value=mock_response) as stripe_post:
            response=self.client.post('/api/billing/subscription/checkout',json={'price':'price_attacker','quantity':999},headers=HEADERS)
            self.assertEqual(response.status_code,200)
            self.assertEqual(self.client.post('/api/billing/subscription/checkout',headers=HEADERS).json['url'],response.json['url'])
            self.assertEqual(stripe_post.call_count,1)
            self.assertTrue(self.client.get('/api/usage',headers=HEADERS).json['subscription_enabled'])
        payload=stripe_post.call_args.kwargs['data']
        self.assertEqual(payload['mode'],'subscription')
        self.assertEqual(payload['line_items[0][price]'],price)
        self.assertEqual(payload['line_items[0][quantity]'],'1')
        self.assertEqual(payload['managed_payments[enabled]'],'true')
        self.assertEqual(self.client.get('/api/billing/subscription/checkout/cs_test_monthly',headers=HEADERS).json['status'],'pending')
        self.assertEqual(self.client.get('/api/billing/subscription/checkout/cs_test_monthly',headers={'Authorization':'Bearer '+'b'*64}).status_code,404)

    def test_monthly_grant_expires_and_failed_job_restores_it(self):
        who=hashlib.sha256(TOKEN.encode()).hexdigest()
        now=int(time.time()); subscription='sub_test_monthly'; customer='cus_test_monthly'
        with module._jobs_conn() as db:
            db.execute('INSERT INTO subscription_checkouts(session,owner,created) VALUES(?,?,?)',('cs_test_monthly',who,now))
        invoice={'id':'in_test_monthly','subscription':subscription,'customer':customer,'status':'paid','amount_paid':3999,
                 'lines':{'data':[{'price':{'id':'price_monthlytest'},'period':{'start':now-60,'end':now+30*86400}}]}}
        with patch.dict(os.environ,{'STRIPE_PRICE_MONTHLY':'price_monthlytest'}):
            # Stripe can deliver the invoice before Checkout; the retry must not grant an orphaned allowance.
            self.assertEqual(self.signed_event({'type':'invoice.payment_succeeded','data':{'object':invoice}}).status_code,503)
            checkout={'id':'cs_test_monthly','mode':'subscription','subscription':subscription,'customer':customer,'client_reference_id':who}
            self.assertEqual(self.signed_event({'type':'checkout.session.completed','data':{'object':checkout}}).status_code,200)
            for _ in range(2):
                self.assertEqual(self.signed_event({'type':'invoice.payment_succeeded','data':{'object':invoice}}).status_code,200)
            wrong_price={**invoice,'id':'in_wrong_price','lines':{'data':[{'price':{'id':'price_other'},'period':{'start':now-60,'end':now+30*86400}}]}}
            self.assertEqual(self.signed_event({'type':'invoice.payment_succeeded','data':{'object':wrong_price}}).status_code,200)
        self.assertEqual(self.client.get('/api/billing/subscription/checkout/cs_test_monthly',headers=HEADERS).json['status'],'paid')
        self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['monthly_remaining'],20)
        first=self.post(); self.finish(first)
        second=self.post(); self.finish(second,'error')
        self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['monthly_remaining'],19)
        third=self.post(); self.assertEqual(self.thread.call_args[0][1]['max_duration'],2700); self.finish(third)
        self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['monthly_remaining'],18)
        with module._jobs_conn() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM subscription_periods').fetchone()[0],1)
            db.execute('UPDATE subscription_periods SET ends=?', (now-1,))
        self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['monthly_remaining'],0)
        daily=self.post(); self.assertEqual(self.thread.call_args[0][1]['max_duration'],600); self.finish(daily)
        self.assertEqual(self.post().status_code,402)
        renewal={**invoice,'id':'in_test_renewal','lines':{'data':[{'price':{'id':'price_monthlytest'},'period':{'start':now-1,'end':now+30*86400}}]}}
        with patch.dict(os.environ,{'STRIPE_PRICE_MONTHLY':'price_monthlytest'}):
            self.assertEqual(self.signed_event({'type':'invoice.payment_succeeded','data':{'object':renewal}}).status_code,200)
        self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['monthly_remaining'],20)

    def test_pipeline_systemexit_is_terminal_and_cleans(self):
        jid='c'*32; module.jobs[jid]={'status':'starting'}
        directory=tempfile.mkdtemp(prefix='adscan-test-')
        with patch.object(module,'download',side_effect=SystemExit('private stack detail')):
            module.run_analysis(jid,'bad','',work_dir=directory)
        self.assertEqual(module.jobs[jid]['status'],'error')
        self.assertNotIn('private stack',module.jobs[jid]['error'])
        self.assertFalse(Path(directory).exists())

    def test_long_url_returns_specific_error_without_retry(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {'ADSCAN_DOWNLOAD_PROXY':'http://127.0.0.1:8080'}), \
             patch.object(downloader, '_supports_impersonate', return_value=None), \
             patch.object(downloader.subprocess, 'run', return_value=Mock(
                 stdout='does not pass filter (duration <=? 600 & !is_live)',
                 stderr='', returncode=0)) as run:
            with self.assertRaisesRegex(ValueError, 'longer than 10 minutes'):
                downloader.download_url('https://www.youtube.com/watch?v=example', Path(directory))
            run.assert_called_once()

    def test_youtube_format_failure_retries_and_restores_clear_message(self):
        output='WARNING: Only images are available for download. Requested format is not available.'
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {'ADSCAN_DOWNLOAD_PROXY':'http://127.0.0.1:8080'}), \
             patch.object(downloader, '_supports_impersonate', return_value=None), \
             patch.object(downloader.subprocess, 'run', return_value=Mock(
                 stdout='', stderr=output, returncode=1)) as run:
            with self.assertRaisesRegex(ValueError, 'upload the video file'):
                downloader.download_url('https://youtu.be/example', Path(directory))
            self.assertEqual(run.call_count, 2)
            self.assertIn('ejs:github', run.call_args_list[0].args[0])
            self.assertIn('youtube:player_client=web_safari', run.call_args_list[1].args[0])

    def test_moment_mode_admitted_and_preserves_question(self):
        response = self.client.post('/api/analyze', headers=HEADERS,
            json={'url':'https://example.com/video.mp4', 'mode':'moments',
                  'question':'Find the red cup with the line this one.'})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(module.resolve_mode('moments'), 'moments')
        self.assertEqual(self.thread.call_args.args[1]['mode'], 'moments')
        self.assertIn('red cup', self.thread.call_args.args[1]['question'])

    def test_transcript_intervals_keep_subsecond_precision(self):
        from transcribe import format_transcript
        text = format_transcript([{'start':1.125,'end':2.875,'text':'This one'},
                                  {'start':3.250,'end':4.500,'text':'This one'}])
        self.assertEqual(text, '[00:01.125-00:02.875] This one\n[00:03.250-00:04.500] This one')

    def test_moments_send_every_sample_time_and_missing_audio_constraint(self):
        jid='d'*32; module.jobs[jid]={'status':'starting'}
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory)/'sample.jpg'
            image.write_bytes(b'fake-image-for-mocked-provider')
            frames = [{'path':str(image),'timestamp_seconds':t} for t in [0.125,1.5,3.875]]
            with patch.object(module,'download',return_value={'video_path':'test'}), \
                 patch.object(module,'get_metadata',return_value={'duration_seconds':5,'width':100,'has_audio':False}), \
                 patch.object(module,'extract',return_value=frames), \
                 patch.object(module,'deduplicate_frames',return_value=frames) as dedup, \
                 patch.object(module.requests,'post',return_value=Mock(status_code=200, json=lambda:{'choices':[{'message':{'content':'Candidate at 00:01.500; visual-only.'}}]})) as paid:
                module.run_analysis(jid,'test','Find the red cup', mode='moments',work_dir=directory)
                messages=paid.call_args.kwargs['json']['messages']
                markers=[c['text'] for c in messages[1]['content'] if c['type']=='text' and c['text'].startswith('[t=')]
                self.assertEqual(markers,['[t=00:00.125]','[t=00:01.500]','[t=00:03.875]'])
                dedup.assert_not_called()
                self.assertIn('No audio transcript is available',messages[0]['content'])
                self.assertIn('possible overlap',messages[0]['content'])
                self.assertEqual(module.jobs[jid]['status'],'done')

    def test_upload_only_links_preserve_allowance(self):
        with patch.dict(os.environ, {'ADSCAN_UPLOAD_ONLY':'1','ADSCAN_MAX_DURATION':'2700'}):
            self.assertEqual(self.post().json['code'],'upload_required')
            usage=self.client.get('/api/usage',headers=HEADERS).json
            self.assertEqual(usage['free_remaining'],1)
            self.assertEqual(usage['max_duration'],600)

    def test_standard_purchase_does_not_unlock_premium_duration(self):
        response=self.post()
        self.assertEqual(response.status_code,202)
        self.assertEqual(self.thread.call_args[0][1]['max_duration'],600)
        self.finish(response)
        who=hashlib.sha256(TOKEN.encode()).hexdigest()
        with module._jobs_conn() as db:
            db.execute('INSERT INTO payments(session,owner,credits,created) VALUES(?,?,?,?)', ('limit-test',who,1,time.time()))
        response=self.post()
        self.assertEqual(response.status_code,202)
        self.assertEqual(self.thread.call_args[0][1]['max_duration'],600)

    def test_native_45_minute_boundary(self):
        import native_video
        with patch.dict(os.environ, {'ADSCAN_MAX_DURATION':'2700','ADSCAN_VIDEO_PROVIDER':'gemini'}), patch.object(module,'download',return_value={'video_path':'test'}), patch.object(native_video,'analyze',return_value={'text':'Plain report','cost':0.01}) as paid:
            for duration, expected in [(2700,'done'),(2701,'error')]:
                jid=str(duration)*8;module.jobs[jid]={'status':'starting'}
                with patch.object(module,'get_metadata',return_value={'duration_seconds':duration,'width':100}):
                    module.run_analysis(jid,'test','',mode='summary',max_duration=2700)
                self.assertEqual(module.jobs[jid]['status'],expected)
            self.assertEqual(paid.call_count,1)

    def test_duration_limit_before_ai(self):
        jid='c'*32; module.jobs[jid]={'status':'starting'}
        with patch.object(module,'download',return_value={'video_path':'test'}), patch.object(module,'get_metadata',return_value={'duration_seconds':601,'width':100}), patch.object(module.requests,'post') as paid:
            module.run_analysis(jid,'test','',mode='shots')
        self.assertIn('10 minutes',module.jobs[jid]['error']); paid.assert_not_called()
        self.assertEqual(module.jobs[jid]['mode'],'shots')

    def test_short_video_audio_transcribes_without_global_whisper(self):
        meta={'has_audio':True}
        with patch.dict(os.environ,{'ADSCAN_ENABLE_WHISPER':'0'}):
            self.assertTrue(module.should_transcribe_audio(meta,10,''))
            self.assertFalse(module.should_transcribe_audio(meta,121,''))
            self.assertFalse(module.should_transcribe_audio(meta,10,'captions'))
            self.assertFalse(module.should_transcribe_audio({'has_audio':False},10,''))

    def test_global_whisper_still_allows_long_video_audio(self):
        with patch.dict(os.environ,{'ADSCAN_ENABLE_WHISPER':'1'}):
            self.assertTrue(module.should_transcribe_audio({'has_audio':True},600,''))

    def test_reaper_does_not_touch_finished_jobs(self):
        for jid,status in [('old','extracting'),('done','done')]:
            module.jobs[jid]={'status':status,'created':1}
        with module._jobs_conn() as db: db.execute('UPDATE jobs SET updated=1')
        self.assertEqual(module.reap_stuck_jobs(),1)
        self.assertEqual(module.jobs['done']['status'],'done')

    def test_worker_deadline_kills_and_cleans(self):
        import subprocess, sys
        jid='d'*32; module.jobs[jid]={'status':'starting'}
        directory=tempfile.mkdtemp(prefix='adscan-deadline-')
        actual_popen=subprocess.Popen
        processes=[]
        def sleeping_worker(*args, **kwargs):
            process=actual_popen([sys.executable,'-c','import time; time.sleep(30)'],stdin=subprocess.PIPE,start_new_session=True)
            processes.append(process)
            return process
        with patch.dict(os.environ,{'ADSCAN_JOB_TIMEOUT':'1'}), patch('service.subprocess.Popen',side_effect=sleeping_worker):
            module.app.extensions['adscan']['supervise']({'job_id':jid,'work_dir':directory})
        self.assertIsNotNone(processes[0].poll())
        self.assertEqual(module.jobs[jid]['status'],'error')
        self.assertFalse(Path(directory).exists())

    def test_upload_size_enforced(self):
        with patch('service.MAX_FILE',2):
            response=self.client.post('/api/analyze-upload',data={'file':(io.BytesIO(b'oversized'),'video.mp4')},headers=HEADERS)
        self.assertEqual(response.status_code,413)
        self.assertEqual(self.client.get('/api/usage',headers=HEADERS).json['free_remaining'],1)

    def test_playlist_disguised_as_upload_is_rejected(self):
        path=Path(TEMP.name)/'fake.mp4'
        path.write_text('#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1/private\n#EXT-X-ENDLIST\n')
        with self.assertRaises(SystemExit): module.get_metadata(str(path))

    def test_cors(self):
        self.assertIsNone(self.client.get('/api/usage',headers={'Origin':'https://evil.example'}).headers.get('Access-Control-Allow-Origin'))
        self.assertEqual(self.client.get('/api/usage',headers={'Origin':'https://adscanvideo.com'}).headers.get('Access-Control-Allow-Origin'),'https://adscanvideo.com')

    def test_local_and_private_urls_blocked(self):
        for url in ('file:///etc/passwd','http://127.0.0.1/x','http://169.254.169.254/','http://[::1]/','http://10.0.0.1/','https://user:password@example.com/'):
            with self.assertRaises(ValueError): validate_url(url)
        with patch('network_guard.socket.getaddrinfo',return_value=[(2,1,6,'',('10.0.0.1',443))]):
            with self.assertRaises(ValueError): public_addresses('rebinding.example',443)

if __name__=='__main__': unittest.main()
