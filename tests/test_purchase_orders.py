"""
Purchase orders from DocVault -> Telegram confirmation -> proforma.
Run:  python3 -m unittest tests.test_purchase_orders -v

The AI client and the Telegram API are faked: no network.
"""
import base64
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, HERE)

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault('QUOTATION_DB', os.path.join(_TMP.name, 'test.db'))
os.environ['APQMS_PO_DIR'] = os.path.join(_TMP.name, 'po')
os.environ.setdefault('ADMIN_PASSWORD', 'Test-Passw0rd!')
os.environ['APQMS_TELEGRAM_BOT_TOKEN'] = '123:TEST'
os.environ['APQMS_TELEGRAM_WEBHOOK_SECRET'] = 'hook-secret'
os.environ['APQMS_TELEGRAM_ALLOWED_CHATS'] = '111'

import http.server                                       # noqa: E402

from utils import http_utils                             # noqa: E402
for _attr, _name in (('_SESSIONS_FILE', 'sessions.json'), ('_CSRF_FILE', 'csrf.json'),
                     ('_ATTEMPTS_FILE', 'attempts.json')):
    setattr(http_utils, _attr, os.path.join(_TMP.name, _name))

import database                                          # noqa: E402
from server import QuotationHandler                      # noqa: E402
from app.assistant import po, po_bot, telegram, tokens   # noqa: E402
from app.vision import extractor                         # noqa: E402
from test_vision import FakeClient                       # noqa: E402

telegram.ASYNC_WEBHOOK = False
po.UPLOAD_DIR = os.environ['APQMS_PO_DIR']

OCR = open(os.path.join(HERE, 'fixtures', 'budhewal_po_ocr.txt'), encoding='utf-8').read()

AI_OUT = {
    'customer_name': 'The Budhewal Co-operative Sugar Mills Ltd.',
    'customer_address': 'V. & P.O. Budhewal (Distt. Ludhiana) 141112, Punjab',
    'customer_gstin': 'O3AAAJT0338G1ZH',
    'po_number': 'PD/9218', 'po_date': '02-11-2026', 'quotation_ref': 'Nil dated 14-10-2026',
    'items': [{'description': 'Cane Carrier Slats', 'specification': 'as per Drg. CE/05/237',
               'quantity': 60, 'unit': 'Nos', 'rate': 1380, 'amount': 82800}],
    'discount_percent': 3, 'discount_amount': 2484, 'gst_percent': 18,
    'price_basis': 'Ex-works, Jalandhar', 'payment_terms': '20% advance & 80% against delivery after inspection',
    'delivery_terms': 'Within 10 days', 'other_terms': 'Jurisdiction: Ludhiana City only.',
    'subtotal': 82800, 'net_total': 80316,
    'needs_review': [{'field': 'po_number', 'reason': 'handwritten; OCR read "rD/ 921 §"'},
                     {'field': 'discount_percent', 'reason': 'no discount line visible; inferred from 82800 -> 80316'}],
}


class PurchaseOrders(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database.init_db()
        db = database.get_db()
        for name in ('Budhewal Coop Sugar Mills Ltd.',):
            if not db.execute("SELECT 1 FROM customers WHERE company_name=?", (name,)).fetchone():
                db.execute("INSERT INTO customers (contact_person, company_name) VALUES ('X', ?)", (name,))
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username='admin'").fetchone()['id']
        db.close()
        cls.token = tokens.create_token(uid, 'docvault')[1]
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), QuotationHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f'http://127.0.0.1:{cls.server.server_address[1]}'
        cls.orig = (telegram._call, telegram._send_document, extractor.available, extractor.make_client)

    @classmethod
    def tearDownClass(cls):
        telegram._call, telegram._send_document, extractor.available, extractor.make_client = cls.orig
        po_bot._forget('tg:111')            # other test modules share the chat id / database
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.sent = []
        telegram._call = lambda m, p=None, timeout=30: self.sent.append((m, p)) or {'ok': True}
        telegram._send_document = lambda chat, name, content, caption='', content_type='': \
            self.sent.append(('doc', name, content))
        self.fake = FakeClient(json.dumps(AI_OUT))
        extractor.available = lambda: (True, '')
        extractor.make_client = lambda: self.fake

    # ── helpers ──
    def api(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={'Authorization': f'Bearer {self.token}',
                                              'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def say(self, text, chat=111):
        self.sent.clear()
        body = json.dumps({'message': {'chat': {'id': chat}, 'text': text}}).encode()
        req = urllib.request.Request(self.base + '/api/v1/telegram/webhook', data=body, method='POST',
                                     headers={'Content-Type': 'application/json',
                                              'X-Telegram-Bot-Api-Secret-Token': 'hook-secret'})
        self.assertEqual(urllib.request.urlopen(req).status, 200)
        return '\n---\n'.join(x[1]['text'] for x in self.sent if x[0] == 'sendMessage')

    def texts(self):
        return '\n---\n'.join(x[1]['text'] for x in self.sent if x[0] == 'sendMessage')

    def post_po(self, ext_id, **extra):
        body = {'source': 'docvault', 'external_id': ext_id, 'title': 'img20261103', 'content': OCR,
                'created': '2026-11-03', 'file_name': 'po.pdf',
                'file_base64': base64.b64encode(b'%PDF-1.4 fake po').decode()}
        body.update(extra)
        return self.api('POST', '/api/v1/purchase_orders', body)

    # ── tests ──
    def test_1_full_flow(self):
        st, out = self.post_po('1')
        self.assertEqual(st, 201, out)
        self.assertTrue(out['created'])
        self.assertEqual(out['telegram_notified'], 1)
        v = out['purchase_order']['values']
        self.assertEqual(v['po_number'], 'PD/9218')
        self.assertEqual(v['customer_gstin'], '03AAAJT0338G1ZH')        # O/0 fixed by layout
        self.assertEqual(out['purchase_order']['customer']['company_name'], 'Budhewal Coop Sugar Mills Ltd.')
        # the AI got the scan itself (PDF document block) plus the OCR text
        content = self.fake.calls[0]['messages'][0]['content']
        self.assertEqual(content[0]['type'], 'document')
        self.assertIn('<ocr_text>', content[1]['text'])
        self.assertIn('Aypee Industries', self.fake.calls[0]['system'][0]['text'])
        # Telegram got the scan and the summary
        self.assertEqual([x[1] for x in self.sent if x[0] == 'doc'], ['po.pdf'])
        msg = self.texts()
        self.assertIn('PO No: ⚠️ ', msg.replace('⚠️ PO No: ', 'PO No: ⚠️ '))
        self.assertIn('Discount: 3% (−Rs. 2,484.00)', msg)
        self.assertIn('Net: Rs. 80,316.00', msg)

        # re-posting the same DocVault document is a no-op
        st, again = self.post_po('1')
        self.assertEqual(st, 200)
        self.assertFalse(again['created'])
        self.assertEqual(again['purchase_order']['id'], out['purchase_order']['id'])

        # corrections in the chat
        reply = self.say('date 2/11/2026\npo PD/9218')
        self.assertIn('Update ho gaya', reply)
        self.assertNotIn('handwritten', reply)                          # corrected field loses its warning
        reply = self.say('qty 60 nos')
        self.assertIn('60 Nos x Rs. 1,380.00', reply)

        reply = self.say('isko proforma bana do')
        self.assertIn('✅ Proforma API-', reply)
        self.assertIn('PO No. PD/9218', reply)
        pdfs = [x for x in self.sent if x[0] == 'doc']
        self.assertTrue(pdfs and pdfs[0][2].startswith(b'%PDF'))

        db = database.get_db()
        pi = db.execute("SELECT * FROM proforma_invoices ORDER BY id DESC LIMIT 1").fetchone()
        it = db.execute("SELECT * FROM proforma_invoice_items WHERE proforma_id=?", (pi['id'],)).fetchone()
        c = db.execute("SELECT company_name FROM customers WHERE id=?", (pi['customer_id'],)).fetchone()
        db.close()
        self.assertEqual((pi['order_no'], pi['order_date']), ('PD/9218', '02-11-2026'))
        self.assertEqual(c['company_name'], 'Budhewal Coop Sugar Mills Ltd.')
        self.assertEqual((it['item_name'], it['quantity'], it['rate']), ('Cane Carrier Slats', 60, 1338.6))
        self.assertAlmostEqual(it['quantity'] * it['rate'], 80316, places=2)
        self.assertIn('less 3% discount', it['specification'])
        self.assertIn('Delivery: Within 10 days', pi['terms'])
        self.assertIn('GST 18% Extra', pi['terms'])

        row = po.get(out['purchase_order']['id'])
        self.assertEqual(row['status'], po.STATUS_CONVERTED)
        self.assertEqual(row['proforma_id'], pi['id'])
        reply = self.say('ok')                                          # nothing pending any more
        self.assertNotIn('Proforma API-', reply)
        reply = self.say('budhewal po')
        self.assertIn('ban chuki hai', reply)

    def test_2_new_customer_and_cancel(self):
        out = dict(AI_OUT, customer_name='Shree Gobind Sugars Ltd', customer_gstin=None)
        self.fake = FakeClient(json.dumps(out))
        st, res = self.post_po('2')
        self.assertEqual(st, 201)
        self.assertIsNone(res['purchase_order']['customer'])
        self.assertIn('match nahi hua', self.texts())
        reply = self.say('ok')
        self.assertIn('ok new', reply)
        reply = self.say('ok new')
        self.assertIn('✅ Proforma API-', reply)
        db = database.get_db()
        self.assertIsNotNone(db.execute("SELECT 1 FROM customers WHERE company_name='Shree Gobind Sugars Ltd'").fetchone())
        db.close()

        self.fake = FakeClient(json.dumps(AI_OUT))
        st, res = self.post_po('3')
        reply = self.say('cancel')
        self.assertIn('chhod diya', reply)
        self.assertEqual(po.get(res['purchase_order']['id'])['status'], po.STATUS_DISMISSED)
        reply = self.say(f'po #{res["purchase_order"]["id"]}')          # reopen
        self.assertIn('Purchase Order #', reply)
        reply = self.say('item 3 rate 5')
        self.assertIn('Item 3 nahi hai', reply)
        reply = self.say('purchase orders')
        self.assertIn('PO PD/9218', reply)

    def test_3_regex_reader_without_ai_key(self):
        extractor.available = lambda: (False, 'no key')
        st, res = self.post_po('4', file_base64=None)
        self.assertEqual(st, 201, res)
        p = res['purchase_order']
        self.assertEqual(p['model'], 'regex')
        v = p['values']
        self.assertEqual(v['customer_gstin'], '03AAAJT0338G1ZH')
        self.assertEqual(v['po_date'], '03-11-2026')                    # garbled on the scan -> DocVault date
        self.assertEqual((v['items'][0]['quantity'], v['items'][0]['rate']), (60, 1380))
        self.assertEqual(v['discount_percent'], 3)
        self.assertEqual(v['gst_percent'], 18)
        self.assertIn('Ex-works', v['price_basis'])
        self.assertEqual(p['customer']['company_name'], 'Budhewal Coop Sugar Mills Ltd.')
        self.assertIn('regex', self.texts())

    def test_4_api_proforma_and_errors(self):
        st, res = self.api('POST', '/api/v1/purchase_orders', {'source': 'docvault'})
        self.assertEqual(st, 400)
        self.assertEqual(res['error'], 'content_required')
        st, res = self.post_po('5', notify=False)
        self.assertEqual(res['telegram_notified'], 0)
        pid = res['purchase_order']['id']
        st, res = self.api('POST', f'/api/v1/purchase_orders/{pid}/proforma', {'po_number': 'PD/9218'})
        self.assertEqual(st, 201, res)
        self.assertEqual(res['document']['order_no'], 'PD/9218')
        st, res = self.api('POST', f'/api/v1/purchase_orders/{pid}/proforma', {})
        self.assertEqual(st, 409)
        st, res = self.api('GET', f'/api/v1/purchase_orders/{pid}')
        self.assertEqual(res['purchase_order']['status'], 'converted')
        req = urllib.request.Request(self.base + f'/api/v1/purchase_orders/{pid}/file',
                                     headers={'Authorization': f'Bearer {self.token}'})
        self.assertEqual(urllib.request.urlopen(req).read(), b'%PDF-1.4 fake po')
        st, res = self.api('GET', '/api/v1/purchase_orders?q=budhewal')
        self.assertTrue(res['purchase_orders'])

    def test_5_corrections_parser(self):
        v = {'items': [{'description': 'A', 'quantity': 1, 'rate': 10}, {'description': 'B', 'quantity': 2, 'rate': 5}]}
        self.assertIsNone(po_bot.parse_corrections('item chain 25.4', v))   # normal bot command
        self.assertIsNone(po_bot.parse_corrections('summary', v))
        ops, notes = po_bot.parse_corrections('rate 12', v)
        self.assertIn('Kaunsa item', notes[0])
        ops, notes = po_bot.parse_corrections('item 2 rate 7\ndiscount 2.5%\ngst 12', v)
        for apply, _ in ops:
            apply(v)
        self.assertEqual((v['items'][1]['rate'], v['discount_percent'], v['gst_percent']), (7, 2.5, 12))
        self.assertEqual(po.fix_gstin('O3AAAJTO338G1ZH'), '03AAAJT0338G1ZH')


if __name__ == '__main__':
    unittest.main()
