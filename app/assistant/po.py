"""
Purchase orders received from customers -> proforma invoices.

A purchase order usually arrives as a scanned page that DocVault (or any
other client) has already OCR'd. It is posted to /api/v1/purchase_orders
with the OCR text and, optionally, the file itself:

    po = receive({'content': ocr_text, 'file_base64': ..., 'file_name': 'po.pdf',
                  'source': 'docvault', 'external_id': '17'}, user_id)

The values (buyer, PO no / date, items, rates, discount, terms) are read by
the same AI provider as the quotation-sheet feature, with a regex reader as
fallback when no AI key is set. Nothing is trusted blindly: every PO is
shown in Telegram, the user corrects what's wrong and says "ok", and only
then `to_proforma()` creates the (Draft) proforma invoice.

Scanned POs often lose a line in OCR (e.g. "Less 3% discount"); the reader
infers it from the totals and flags it for review rather than guessing
silently.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import threading
from datetime import datetime

from database import DB_PATH, get_db
from app.assistant import core
from app.assistant.core import PROFORMA, AssistantError
from app.assistant.parser import norm_unit

MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_CONTENT_CHARS = 20000
MAX_AI_TEXT_CHARS = 12000
MAX_AI_PDF_BYTES = 8 * 1024 * 1024
UPLOAD_DIR = os.environ.get('APQMS_PO_DIR') or os.path.join(
    os.path.dirname(os.path.abspath(DB_PATH)), 'po_uploads')

OUR_COMPANY = os.environ.get('APQMS_COMPANY_NAME') or 'Aypee Industries'

STATUS_EXTRACTED = 'extracted'
STATUS_FAILED = 'failed'
STATUS_CONVERTED = 'converted'
STATUS_DISMISSED = 'dismissed'
OPEN_STATUSES = (STATUS_EXTRACTED, STATUS_FAILED)

_MEDIA = {'.pdf': 'application/pdf', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png',
          '.webp': 'image/webp', '.gif': 'image/gif', '.tif': 'image/tiff', '.tiff': 'image/tiff'}

_ready = False
_lock = threading.Lock()


# ─────────────────────────────────────────────────────────────
#  Storage
# ─────────────────────────────────────────────────────────────
def ensure_schema():
    global _ready
    if _ready:
        return
    with _lock:
        if _ready:
            return
        db = get_db()
        try:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS purchase_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL DEFAULT 'api',
                external_id TEXT,
                title TEXT,
                content TEXT,
                file_name TEXT,
                stored_file TEXT,
                media_type TEXT,
                file_sha256 TEXT,
                status TEXT NOT NULL DEFAULT 'extracted',
                extracted TEXT,
                draft TEXT,
                model TEXT,
                error TEXT,
                customer_id INTEGER REFERENCES customers(id) ON DELETE SET NULL,
                proforma_id INTEGER REFERENCES proforma_invoices(id) ON DELETE SET NULL,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE UNIQUE INDEX IF NOT EXISTS ux_purchase_orders_ext
                ON purchase_orders(source, external_id);
            """)
            db.commit()
        finally:
            db.close()
        _ready = True


def _loads(v):
    if not v:
        return None
    try:
        return json.loads(v)
    except ValueError:
        return None


def _row(r):
    if r is None:
        return None
    d = dict(r)
    d['extracted'] = _loads(d.get('extracted'))
    d['draft'] = _loads(d.get('draft'))
    return d


def get(po_id):
    ensure_schema()
    try:
        po_id = int(str(po_id).lstrip('#').strip())
    except (TypeError, ValueError):
        return None
    db = get_db()
    try:
        return _row(db.execute("SELECT * FROM purchase_orders WHERE id=?", (po_id,)).fetchone())
    finally:
        db.close()


def require(po_id):
    po = get(po_id)
    if po is None:
        raise AssistantError(f'Purchase order #{po_id} nahi mila.', 'not_found', 404)
    return po


def values_of(po):
    v = po.get('draft') or po.get('extracted') or empty_values()
    v.setdefault('items', [])
    return v


def save_draft(po_id, values):
    ensure_schema()
    db = get_db()
    try:
        db.execute("UPDATE purchase_orders SET draft=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                   (json.dumps(values), int(po_id)))
        db.commit()
    finally:
        db.close()


def set_status(po_id, status, **cols):
    ensure_schema()
    sets, params = ['status=?', 'updated_at=CURRENT_TIMESTAMP'], [status]
    for k in ('proforma_id', 'customer_id', 'error'):
        if k in cols:
            sets.append(f'{k}=?')
            params.append(cols[k])
    db = get_db()
    try:
        db.execute(f"UPDATE purchase_orders SET {', '.join(sets)} WHERE id=?", params + [int(po_id)])
        db.commit()
    finally:
        db.close()


def list_pos(q='', status='', limit=10):
    ensure_schema()
    try:
        limit = max(1, min(int(limit or 10), 100))
    except (TypeError, ValueError):
        limit = 10
    db = get_db()
    try:
        rows = [_row(r) for r in db.execute(
            "SELECT * FROM purchase_orders ORDER BY id DESC LIMIT 500").fetchall()]
    finally:
        db.close()
    q = (q or '').strip().lower()
    out = []
    for po in rows:
        if status and po['status'] != status:
            continue
        if q:
            v = values_of(po)
            hay = ' '.join(str(x or '') for x in (v.get('customer_name'), v.get('_customer_name'),
                                                  v.get('po_number'), po.get('title'))).lower()
            words = [w for w in re.split(r'\W+', q) if w]
            if not all(w in hay for w in words):
                continue
        out.append(po)
        if len(out) >= limit:
            break
    return out


def file_bytes(po):
    if not po or not po.get('stored_file'):
        return None
    path = os.path.join(UPLOAD_DIR, os.path.basename(po['stored_file']))
    try:
        with open(path, 'rb') as f:
            return f.read()
    except OSError:
        return None


# ─────────────────────────────────────────────────────────────
#  Extraction schema / prompt / validation
# ─────────────────────────────────────────────────────────────
def _nullable(t):
    return {'anyOf': [{'type': t}, {'type': 'null'}]}


PO_SCHEMA = {
    'type': 'object',
    'properties': {
        'customer_name': _nullable('string'),
        'customer_address': _nullable('string'),
        'customer_gstin': _nullable('string'),
        'po_number': _nullable('string'),
        'po_date': _nullable('string'),
        'quotation_ref': _nullable('string'),
        'items': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'description': {'type': 'string'},
                    'specification': _nullable('string'),
                    'quantity': _nullable('number'),
                    'unit': _nullable('string'),
                    'rate': _nullable('number'),
                    'amount': _nullable('number'),
                },
                'required': ['description', 'specification', 'quantity', 'unit', 'rate', 'amount'],
                'additionalProperties': False,
            },
        },
        'discount_percent': _nullable('number'),
        'discount_amount': _nullable('number'),
        'gst_percent': _nullable('number'),
        'price_basis': _nullable('string'),
        'payment_terms': _nullable('string'),
        'delivery_terms': _nullable('string'),
        'other_terms': _nullable('string'),
        'subtotal': _nullable('number'),
        'net_total': _nullable('number'),
        'needs_review': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {'field': {'type': 'string'}, 'reason': {'type': 'string'}},
                'required': ['field', 'reason'],
                'additionalProperties': False,
            },
        },
    },
    'required': ['customer_name', 'customer_address', 'customer_gstin', 'po_number', 'po_date',
                 'quotation_ref', 'items', 'discount_percent', 'discount_amount', 'gst_percent',
                 'price_basis', 'payment_terms', 'delivery_terms', 'other_terms', 'subtotal',
                 'net_total', 'needs_review'],
    'additionalProperties': False,
}

TEXT_FIELDS = ('customer_name', 'customer_address', 'customer_gstin', 'po_number', 'po_date',
               'quotation_ref', 'price_basis', 'payment_terms', 'delivery_terms', 'other_terms')
NUM_FIELDS = ('discount_percent', 'discount_amount', 'gst_percent', 'subtotal', 'net_total')


def empty_values():
    v = {k: None for k in TEXT_FIELDS + NUM_FIELDS}
    v['items'] = []
    v['needs_review'] = []
    return v


SYSTEM_PROMPT = f"""You read purchase orders (PO) that customers send to our company, {OUR_COMPANY}
(a supplier in Jalandhar, Punjab, India). You get the OCR text of a scanned PO and sometimes
the scan itself. Return the PO's values as JSON.

Rules:
- customer_* is the BUYER who issued the PO (usually printed in the letterhead at the top).
  It is NEVER {OUR_COMPANY} — that is us, the party the PO is addressed "To".
- customer_gstin: the buyer's GSTIN (15 characters), fixing obvious OCR confusions (O/0, I/1, S/5)
  only when the pattern makes it certain; otherwise copy it and flag it.
- po_number / po_date: the order's own number and date (often handwritten — read the scan if given).
  Write dates as DD-MM-YYYY. OCR often garbles handwriting; when unsure, give your best reading
  and add a needs_review entry saying what you saw.
- items: one entry per ordered line. description = the material name exactly as written,
  specification = drawing no. / size / grade if given separately (else null),
  quantity and unit (Nos, Mtr, Kg, Set ...), rate per unit before any discount, amount = qty x rate.
  OCR noise like "B60 Nos." for "60 Nos." should be corrected using rate x qty = amount.
- discount: if the PO says "less X% discount", fill discount_percent and discount_amount.
  If no discount line is visible but the net total is lower than the sum of the items and the
  difference is a round percentage (e.g. 82800 -> 80316 is exactly 3%), fill it in AND add a
  needs_review entry explaining that it was inferred from the totals.
- subtotal = sum of item amounts; net_total = after discount, before GST.
- gst_percent from "GST extra @18%" etc. price_basis like "Ex-works Jalandhar".
  payment_terms and delivery_terms as short clean sentences. other_terms: any other condition
  worth keeping on the proforma (jurisdiction, special instructions), else null.
- Never invent values: unknown -> null. Use needs_review for every value you are not sure of.
"""

USER_PROMPT = """Read this purchase order. OCR text follows (it may contain errors).{hints}

<ocr_text>
{text}
</ocr_text>"""


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r'(?i)rs\.?|₹|/-|,', '', str(v)).strip()
    m = re.search(r'-?\d+(?:\.\d+)?', s)
    return float(m.group(0)) if m else None


def validate(raw):
    """Clean the model's (or the regex reader's) output; adds review flags
    for arithmetic that doesn't add up. -> (values, problems)"""
    v = empty_values()
    raw = raw if isinstance(raw, dict) else {}
    for k in TEXT_FIELDS:
        val = raw.get(k)
        v[k] = str(val).strip()[:1000] if val not in (None, '') else None
    for k in NUM_FIELDS:
        v[k] = _num(raw.get(k))
    if v['customer_gstin']:
        v['customer_gstin'] = fix_gstin(v['customer_gstin'])
    review = []
    for it in raw.get('needs_review') or []:
        if isinstance(it, dict) and it.get('field'):
            review.append({'field': str(it['field'])[:60], 'reason': str(it.get('reason') or '')[:300]})
    items = []
    for i, it in enumerate(raw.get('items') or [], 1):
        if not isinstance(it, dict):
            continue
        desc = str(it.get('description') or '').strip()
        if not desc:
            continue
        line = {'description': desc[:300],
                'specification': (str(it.get('specification')).strip()[:300] or None)
                if it.get('specification') else None,
                'quantity': _num(it.get('quantity')), 'unit': (str(it.get('unit') or '').strip()[:20] or None),
                'rate': _num(it.get('rate')), 'amount': _num(it.get('amount'))}
        q, r, a = line['quantity'], line['rate'], line['amount']
        if q and r and a and abs(q * r - a) > max(1.0, a * 0.005):
            review.append({'field': f'item {i}', 'reason': f'qty x rate = {q * r:g} but amount on PO is {a:g}'})
        if q is None or r is None:
            review.append({'field': f'item {i}', 'reason': 'quantity / rate missing'})
        items.append(line)
    v['items'] = items[:core.MAX_ITEMS_PER_DOC]
    if not items:
        review.append({'field': 'items', 'reason': 'koi item nahi mila'})
    sub = sum((it['quantity'] or 0) * (it['rate'] or 0) for it in items)
    if v['subtotal'] is None and sub:
        v['subtotal'] = round(sub, 2)
    if v['discount_percent'] is None and v['discount_amount'] and sub:
        v['discount_percent'] = round(v['discount_amount'] * 100 / sub, 3)
    if v['discount_percent'] and v['discount_amount'] is None and sub:
        v['discount_amount'] = round(sub * v['discount_percent'] / 100, 2)
    if v['discount_percent'] is not None and not (0 <= v['discount_percent'] < 100):
        review.append({'field': 'discount_percent', 'reason': f'{v["discount_percent"]}% sahi nahi lagta'})
        v['discount_percent'] = None
    for k in ('customer_name', 'po_number', 'po_date'):
        if not v[k] and not any(r['field'] == k for r in review):
            review.append({'field': k, 'reason': 'PO mein nahi mila'})
    if v['customer_name'] and core._company_key(v['customer_name']) == core._company_key(OUR_COMPANY):
        review.append({'field': 'customer_name', 'reason': f'{OUR_COMPANY} hum khud hain — buyer ka naam dein'})
        v['customer_name'] = None
    v['needs_review'] = review
    return v, review


# ── regex reader (no AI key) ─────────────────────────────────
_TO_DIGIT = str.maketrans({'O': '0', 'Q': '0', 'D': '0', 'I': '1', 'L': '1', 'S': '5', 'B': '8', 'Z': '2', 'G': '6'})
_TO_ALPHA = str.maketrans({'0': 'O', '1': 'I', '5': 'S', '8': 'B', '2': 'Z', '6': 'G'})


def fix_gstin(g):
    """Undo common OCR swaps using the GSTIN layout: 2 digits (state),
    PAN (5 letters, 4 digits, 1 letter), entity no., 'Z', check char."""
    g = re.sub(r'[^0-9A-Za-z]', '', str(g or '')).upper()
    if len(g) != 15:
        return g
    c = list(g)
    for i in (0, 1, 7, 8, 9, 10):
        c[i] = c[i].translate(_TO_DIGIT)
    for i in (2, 3, 4, 5, 6, 11):
        c[i] = c[i].translate(_TO_ALPHA)
    if c[13] == '2':
        c[13] = 'Z'
    return ''.join(c)


_UNITS = r'(?:nos?|pcs?|pieces?|mtrs?|meters?|metres?|kgs?|sets?|pairs?|ltrs?|rolls?|bags?|tons?|ft|box(?:es)?)'
_DATE = r'(\d{1,2})\s*[./\-]\s*(\d{1,2})\s*[./\-]\s*(\d{2,4})'


def heuristic_extract(text, hints=None):
    """Best-effort reading of common Indian PO layouts. Everything it
    returns is flagged for review — it only saves typing."""
    hints = hints or {}
    lines = [l.strip() for l in (text or '').splitlines() if l.strip()]
    raw = empty_values()
    review = [{'field': '*', 'reason': 'AI key set nahi hai — values regex se padhi gayi hain, sab check karein'}]
    to_idx = next((i for i, l in enumerate(lines) if re.match(r'^to\b', l, re.I)), len(lines))
    org_re = re.compile(r'\b(ltd|limited|mills?|pvt|private|co-?op|corporation|industries|enterprises|company|udyog)\b', re.I)
    for l in lines[:to_idx]:
        if org_re.search(l) and not re.search(r'gst|e-?mail|phone|mobile', l, re.I) \
                and core._company_key(l) != core._company_key(OUR_COMPANY):
            raw['customer_name'] = re.sub(r'[^\w&.,()\- ]+', '', l).strip(' .,')
            break
    m = re.search(r'\bGST(?:IN)?\s*(?:No\.?)?\s*[:\-]?\s*([0-9A-Z]{15})\b', text or '', re.I)
    if m:
        raw['customer_gstin'] = fix_gstin(m.group(1))
    m = re.search(r'(?:P\.?\s*O\.?|order)\s*(?:No|Number)\.?\s*[:\-]?\s*([A-Z0-9][A-Z0-9/\-]*\s*/?\s*\d+)', text or '', re.I) \
        or re.search(r'\bNo\.\s*([A-Z]{1,4}\s*/\s*\d{2,6})', text or '', re.I)
    if m:
        raw['po_number'] = re.sub(r'\s+', '', m.group(1))
    for l in lines:
        if re.search(r'quotation|enquiry|inquiry|ref', l, re.I):
            continue                                   # that's the date of OUR quotation
        m = re.search(r'date[d.:\s]*' + _DATE, l, re.I)
        if m:
            d, mo, y = m.groups()
            y = ('20' + y) if len(y) == 2 else y
            if 1 <= int(d) <= 31 and 1 <= int(mo) <= 12:
                raw['po_date'] = f'{int(d):02d}-{int(mo):02d}-{y}'
                break
    if not raw['po_date'] and hints.get('created'):
        raw['po_date'] = hints['created']
        review.append({'field': 'po_date', 'reason': 'PO par date padh nahi paya — DocVault ki date li hai'})
    m = re.search(r'quotation\s*No\.?\s*([\w/\-]+)\s*dated\s*' + _DATE, text or '', re.I)
    if m:
        raw['quotation_ref'] = f'{m.group(1)} dated {m.group(2)}-{m.group(3)}-{m.group(4)}'
    item_re = re.compile(r'^(?P<desc>[A-Za-z].*?)\s*[|:]?\s*[A-Za-z]?(?P<qty>\d+(?:\.\d+)?)\s*(?P<unit>' + _UNITS +
                         r')\.?\s*[|:]?\s*(?:@\s*)?(?:rs\.?\s*)?(?P<rate>\d[\d,]*\.\d{1,2})\s*[-|:]?\s*(?P<amt>\d[\d,]*\.\d{1,2})?',
                         re.I)
    for l in lines:
        m = item_re.search(l)
        if m:
            raw['items'].append({'description': m.group('desc').strip(' |:-'), 'specification': None,
                                 'quantity': m.group('qty'), 'unit': m.group('unit').title(),
                                 'rate': m.group('rate'), 'amount': m.group('amt')})
    m = re.search(r'(?:less|disc(?:ount)?)\D{0,15}?(\d+(?:\.\d+)?)\s*%', text or '', re.I)
    if m:
        raw['discount_percent'] = m.group(1)
    m = re.search(r'G\.?\s*S\.?\s*T\.?.{0,25}?(\d{1,2})\s*%', text or '', re.I)
    if m:
        raw['gst_percent'] = m.group(1)
    for key, pat in (('price_basis', r'price\s*(?:at|basis)?'), ('payment_terms', r'payment'),
                     ('delivery_terms', r'delivery(?:\s*period)?')):
        for i, l in enumerate(lines):
            mm = re.search(r'\b' + pat + r'\b\s*[:\]>|\-]*\s*(.+)$', l, re.I)
            if mm and len(mm.group(1)) > 3:
                val = mm.group(1).strip()
                if key == 'payment_terms' and i + 1 < len(lines) and not re.match(r'^\d+\.', lines[i + 1]):
                    val += ' ' + lines[i + 1]
                raw[key] = val
                break
    # Totals: a discount whose line OCR dropped shows up as two totals.
    amounts = [float(x.replace(',', '')) for x in re.findall(r'\b(\d{1,3}(?:,\d{2,3})*\.\d{2}|\d{4,}\.\d{2})\b', text or '')]
    sub = sum(_num(it['quantity']) * _num(it['rate']) for it in raw['items']
              if _num(it['quantity']) and _num(it['rate']))
    if sub and raw['discount_percent'] is None:
        for a in amounts:
            if 0 < a < sub:
                pct = (sub - a) * 100 / sub
                if abs(pct - round(pct * 2) / 2) < 0.01 and 0 < pct <= 30:
                    raw['discount_percent'] = round(pct * 2) / 2
                    review.append({'field': 'discount_percent',
                                   'reason': f'discount line nahi mili; total {a:g} se {raw["discount_percent"]:g}% nikala'})
                    break
    raw['needs_review'] = review
    return raw


# ─────────────────────────────────────────────────────────────
#  Receiving a PO
# ─────────────────────────────────────────────────────────────
def _media_type(name, data):
    ext = os.path.splitext(name or '')[1].lower()
    if data[:5] == b'%PDF-':
        return 'application/pdf'
    from app.vision.extractor import sniff_media_type
    return sniff_media_type(data) or _MEDIA.get(ext) or 'application/octet-stream'


def _attachments(data, media_type):
    """Content blocks so the model can read the handwriting itself."""
    if not data:
        return []
    from app.vision import extractor
    if media_type == 'application/pdf':
        if len(data) > MAX_AI_PDF_BYTES or extractor.ai_settings()['protocol'] == 'openai':
            return []
        return [{'type': 'document', 'source': {'type': 'base64', 'media_type': 'application/pdf',
                                                'data': base64.standard_b64encode(data).decode('ascii')}}]
    if media_type.startswith('image/') and media_type != 'image/tiff':
        try:
            img, mt, _ = extractor.preprocess(data)
        except extractor.ExtractionError:
            return []
        return [{'type': 'image', 'source': {'type': 'base64', 'media_type': mt,
                                             'data': base64.standard_b64encode(img).decode('ascii')}}]
    return []


def _ai_extract(text, data, media_type, hints):
    """Seam for tests. -> (values, model)"""
    from app.vision import extractor
    hint = ''
    if hints.get('created'):
        hint += f"\nThe document management system dated this document {hints['created']}."
    if hints.get('title'):
        hint += f"\nIts title there: {hints['title']}."
    prompt = USER_PROMPT.format(hints=hint, text=(text or '(no OCR text — read the attached scan)')[:MAX_AI_TEXT_CHARS])
    att = _attachments(data, media_type)
    try:
        res = extractor.run_structured(prompt, SYSTEM_PROMPT, PO_SCHEMA, validate, attachments=att)
    except extractor.ExtractionError:
        if not att or not text:
            raise
        res = extractor.run_structured(prompt, SYSTEM_PROMPT, PO_SCHEMA, validate)   # gateway refused the file
    return res.data, res.model


def extract(text, data=None, media_type=None, hints=None):
    """-> (values, model_name, error_or_None). Never raises."""
    from app.vision import extractor
    hints = hints or {}
    ok, reason = extractor.available()
    if ok:
        try:
            values, model = _ai_extract(text, data, media_type, hints)
            return values, model, None
        except extractor.ExtractionError as e:
            err = e.message
        except Exception as e:                         # never lose the PO over a reader bug
            err = f'{type(e).__name__}: {e}'
    else:
        err = None
    if not text:
        return empty_values(), None, err or reason
    values, _ = validate(heuristic_extract(text, hints))
    if err:
        values['needs_review'].insert(0, {'field': '*', 'reason': f'AI se nahi padh paya ({err[:150]}) — regex reader use hua'})
    return values, 'regex', None


def _match_customer(values):
    """Fill _customer_id when the buyer is clearly one of our customers."""
    name, gstin = values.get('customer_name'), (values.get('customer_gstin') or '').upper()
    db = get_db()
    try:
        if len(gstin) == 15:
            r = db.execute("SELECT * FROM customers WHERE UPPER(gstin)=? AND COALESCE(is_active,1)=1",
                           (gstin,)).fetchone()
            if r:
                values['_customer_id'], values['_customer_name'] = r['id'], r['company_name']
                return values
    finally:
        db.close()
    if name:
        for ref in (name, re.sub(r'(?i)^the\s+', '', name)):
            try:
                c = core.resolve_customer(ref)
                values['_customer_id'], values['_customer_name'] = c['id'], c['company_name']
                return values
            except AssistantError as e:
                if e.detail.get('suggestions'):
                    values['_customer_suggestions'] = e.detail['suggestions'][:5]
    return values


def receive(payload, user_id):
    """Store a PO and read its values. Re-posting the same source /
    external_id returns the stored PO (re-read only with "reextract": true
    and only while it isn't converted). -> (po, created_bool)"""
    ensure_schema()
    if not isinstance(payload, dict):
        raise AssistantError('Body must be a JSON object.')
    content = str(payload.get('content') or payload.get('text') or '')[:MAX_CONTENT_CHARS].strip()
    data = None
    if payload.get('file_base64'):
        try:
            data = base64.b64decode(str(payload['file_base64']), validate=False)
        except (binascii.Error, ValueError):
            raise AssistantError('file_base64 is not valid base64.', 'invalid_file')
        if len(data) > MAX_FILE_BYTES:
            raise AssistantError(f'File is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.', 'file_too_large', 413)
    if not content and not data:
        raise AssistantError('"content" (OCR text) or "file_base64" is required.', 'content_required')
    source = re.sub(r'[^\w.\-]+', '', str(payload.get('source') or 'api'))[:40] or 'api'
    external_id = str(payload.get('external_id') or '').strip()[:100] or None
    title = str(payload.get('title') or '').strip()[:300]
    file_name = os.path.basename(str(payload.get('file_name') or ''))[:200] or None
    created = str(payload.get('created') or '')[:30].strip()
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', created)
    if m:                                              # ISO (DocVault) -> DD-MM-YYYY like the rest of APQMS
        created = f'{m.group(3)}-{m.group(2)}-{m.group(1)}'
    hints = {'created': created, 'title': title}

    if external_id:
        db = get_db()
        try:
            old = _row(db.execute("SELECT * FROM purchase_orders WHERE source=? AND external_id=?",
                                  (source, external_id)).fetchone())
        finally:
            db.close()
        if old and (not payload.get('reextract') or old['status'] == STATUS_CONVERTED):
            return old, False

    media_type = _media_type(file_name, data) if data else None
    values, model, err = extract(content, data, media_type, hints)
    values = _match_customer(values)
    status = STATUS_FAILED if err else STATUS_EXTRACTED

    stored, sha = None, None
    if data:
        sha = hashlib.sha256(data).hexdigest()
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        ext = os.path.splitext(file_name or '')[1].lower() or {'application/pdf': '.pdf', 'image/jpeg': '.jpg',
                                                               'image/png': '.png'}.get(media_type, '.bin')
        stored = f'po_{datetime.now():%Y%m%d%H%M%S}_{sha[:12]}{ext if re.fullmatch(r"\.[a-z0-9]{1,5}", ext) else ".bin"}'
        with open(os.path.join(UPLOAD_DIR, stored), 'wb') as f:
            f.write(data)

    db = get_db()
    try:
        cur = db.execute(
            "SELECT id FROM purchase_orders WHERE source=? AND external_id=?", (source, external_id)
        ).fetchone() if external_id else None
        if cur:
            db.execute("UPDATE purchase_orders SET title=?, content=?, file_name=COALESCE(?, file_name), "
                       "stored_file=COALESCE(?, stored_file), media_type=COALESCE(?, media_type), "
                       "file_sha256=COALESCE(?, file_sha256), status=?, extracted=?, draft=NULL, model=?, "
                       "error=?, customer_id=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                       (title, content, file_name, stored, media_type, sha, status, json.dumps(values), model,
                        err, values.get('_customer_id'), cur['id']))
            po_id = cur['id']
        else:
            po_id = db.execute(
                "INSERT INTO purchase_orders (source, external_id, title, content, file_name, stored_file, "
                "media_type, file_sha256, status, extracted, model, error, customer_id, created_by) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source, external_id, title, content, file_name, stored, media_type, sha, status,
                 json.dumps(values), model, err, values.get('_customer_id'), user_id)).lastrowid
        db.commit()
    finally:
        db.close()
    return get(po_id), True


# ─────────────────────────────────────────────────────────────
#  PO -> proforma
# ─────────────────────────────────────────────────────────────
def net_rate(rate, discount_percent):
    if not discount_percent:
        return rate
    return round(rate * (1 - discount_percent / 100.0), 2)


def proforma_lines(values):
    d = values.get('discount_percent') or 0
    lines = []
    for it in values.get('items') or []:
        spec = it.get('specification') or ''
        if d and it.get('rate'):
            spec = (spec + '; ' if spec else '') + f'Basic rate Rs. {core._fmt_num(it["rate"])} less {core._fmt_num(d)}% discount'
        lines.append({'item': it['description'], 'specification': spec[:300], 'quantity': it.get('quantity'),
                      'unit': norm_unit(it.get('unit') or '') or (it.get('unit') or core.DEFAULT_UNIT),
                      'rate': net_rate(it['rate'], d) if it.get('rate') else None, 'no_catalog': True})
    return lines


def proforma_terms(values):
    t = []
    if values.get('price_basis'):
        t.append(f'Price: {values["price_basis"]}')
    gst = values.get('gst_percent')
    t.append(f'GST {core._fmt_num(gst) if gst is not None else core.GST_PERCENT}% Extra as applicable.')
    if values.get('payment_terms'):
        t.append(f'Payment: {values["payment_terms"]}')
    if values.get('delivery_terms'):
        t.append(f'Delivery: {values["delivery_terms"]}')
    if values.get('other_terms'):
        t.append(values['other_terms'])
    return '\n'.join(f'{i}. {x}' for i, x in enumerate(t, 1)) or core.DEFAULT_TERMS


def check(values):
    """Problems that block making the proforma."""
    out = []
    if not values.get('_customer_id'):
        out.append('Customer set nahi hai.')
    if not values.get('items'):
        out.append('Koi item nahi hai.')
    for i, it in enumerate(values.get('items') or [], 1):
        if not it.get('quantity') or not it.get('rate'):
            out.append(f'Item {i} ki qty / rate missing hai.')
    return out


def to_proforma(po_id, user_id, values=None):
    po = require(po_id)
    if po['status'] == STATUS_CONVERTED and po.get('proforma_id'):
        try:
            doc = core.get_document(PROFORMA, po['proforma_id'])
            raise AssistantError(f'Is PO ki proforma pehle hi ban chuki hai: {doc["number"]}.',
                                 'already_converted', 409, {'document': doc})
        except AssistantError as e:
            if e.code == 'already_converted':
                raise
    values = values or values_of(po)
    problems = check(values)
    if problems:
        raise AssistantError(' '.join(problems), 'po_incomplete', 422, {'issues': problems})
    subject = 'Supply against your Purchase Order'
    if values.get('po_number'):
        subject += f' No. {values["po_number"]}' + (f' dated {values["po_date"]}' if values.get('po_date') else '')
    # Notes are printed on the customer's PDF: keep internal ids out (the PO record links to the proforma).
    ref = values.get('quotation_ref') or ''
    notes = f'Reference: our quotation {ref}' if ref and not re.match(r'(?i)^\s*nil\b', ref) else ''
    doc = core.create_document(PROFORMA, {
        'customer_id': values['_customer_id'], 'items': proforma_lines(values),
        'order_no': values.get('po_number') or '', 'order_date': values.get('po_date') or '',
        'subject': subject[:500], 'terms': proforma_terms(values), 'notes': notes,
    }, user_id)
    set_status(po['id'], STATUS_CONVERTED, proforma_id=doc['id'], customer_id=values['_customer_id'])
    doc['purchase_order_id'] = po['id']
    return doc


def public(po):
    """API representation."""
    v = values_of(po)
    return {'id': po['id'], 'source': po['source'], 'external_id': po['external_id'], 'title': po['title'],
            'status': po['status'], 'error': po['error'], 'model': po['model'],
            'created_at': po['created_at'], 'proforma_id': po['proforma_id'],
            'customer': {'id': v.get('_customer_id'), 'company_name': v.get('_customer_name')}
            if v.get('_customer_id') else None,
            'values': {k: val for k, val in v.items() if not k.startswith('_')}}
