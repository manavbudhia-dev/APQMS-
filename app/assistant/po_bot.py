"""
Telegram / chat flow for purchase orders received from DocVault (or any
client posting to /api/v1/purchase_orders):

  1. PO arrives              -> bot sends the values it read (⚠️ = check this)
  2. user corrects if needed -> "po PD/9218", "date 02-11-2026", "rate 1380",
                                "discount 3", "customer Budhewal", "item 2 qty 10"
  3. "ok" / "proforma bana do" -> Draft proforma + PDF in the chat
     ("ok new" first adds the buyer as a new customer; "cancel" drops the PO)

Lookups any time: "purchase orders", "budhewal po", "po #12".
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from app.assistant import core, po, tokens
from app.assistant.core import PROFORMA, AssistantError

PENDING_DAYS = 7

_OK_RE = re.compile(r'^\s*(?:ok|okay|okk|haan|han|ha|yes|confirm|confirmed|sahi(?:\s+hai)?|theek(?:\s+hai)?|'
                    r'thik(?:\s+hai)?|done|chalo)\b[\s,:-]*(.*)$', re.I | re.S)
_MAKE_RE = re.compile(r'^\s*(?:(?:is|iss|isko|isse|iska|po|p\.o\.?|is\s+po)\s*(?:ka|ki|ke|se)?\s*)?'
                      r'(?:proforma|performa|pi)\s*(?:bana|banao|bana\s+do|banado|bnado|bna\s+do|create|make)?\s*'
                      r'(?:do|dijiye|please|pls)?\s*$', re.I)
_ISKO_RE = re.compile(r'^\s*(?:is|iss|isko|isse|iska)\b', re.I)
_CANCEL_RE = re.compile(r'^\s*(?:cancel|radd|chhodo|chodo|rehne\s+do|discard|dismiss)\b', re.I)
_SHOW_RE = re.compile(r'^\s*(?:show|dikhao|values|details)\s*$', re.I)

_LIST_RE = re.compile(r'^\s*/?(?:purchase\s*orders?|po\s*list|pos|p\.?\s*o\.?s|recent\s+pos?|'
                      r'(?:sab|all|naye|new)\s+pos?)\s*$', re.I)
_OPEN_RE = re.compile(r'^\s*/?(?:po|p\.o\.?|purchase\s*order)\s*#\s*(\d+)\s*$', re.I)
_FIND_RE = re.compile(r'^\s*(?P<name>[a-z][\w .&\-]*?)\s+(?:ka|ki|ke|wala|vala)?\s*(?:po|p\.o\.?|purchase\s*order)'
                      r'(?:\s+(?:dikhao|dikha|show|details|kholo|bhejo))?\s*$', re.I)
_FIND2_RE = re.compile(r'^\s*/?(?:po|purchase\s*order)\s+(?:of\s+|for\s+)?(?P<name>[a-z][\w .&\-]{2,})$', re.I)

_UNIT_WORDS = r'nos?|pcs?|mtrs?|kgs?|sets?|pairs?|ltrs?|rolls?|bags?|tons?|ft|box'


def _key(chat_key):
    return f'{chat_key}|po'


# ── pending PO per chat ──────────────────────────────────────
def remember(chat_key, po_id):
    tokens.remember(_key(chat_key), 'po', po_id)


def _forget(chat_key):
    tokens.remember(_key(chat_key), 'po', None)


def _parse_ts(s):
    try:
        return datetime.strptime(str(s)[:19], '%Y-%m-%d %H:%M:%S')
    except (TypeError, ValueError):
        return None


def pending(chat_key):
    kind, pid, ts = tokens.recall_full(_key(chat_key))
    if kind != 'po' or not pid:
        return None, None
    row = po.get(pid)
    if row is None or row['status'] not in po.OPEN_STATUSES:
        return None, None
    t = _parse_ts(ts)
    if t and datetime.now(timezone.utc).replace(tzinfo=None) - t > timedelta(days=PENDING_DAYS):
        return None, None
    return row, t


# ── formatting ───────────────────────────────────────────────
def _rs(v):
    from app.assistant.bot import rs
    return rs(v)


def _q(v):
    return core._fmt_num(v) if v is not None else '—'


def summary(row, values=None, headline=None):
    v = values or po.values_of(row)
    flagged = {}
    corrected = set(v.get('_corrected') or [])
    for it in v.get('needs_review') or []:
        if it['field'] not in corrected:
            flagged.setdefault(it['field'], []).append(it['reason'])

    def mark(*fields):
        return '⚠️ ' if any(f in flagged for f in fields) else ''

    src = f" ({row['source']}: {row['title']})" if row.get('title') else (f" ({row['source']})" if row.get('source') else '')
    lines = [headline or f'📥 Purchase Order #{row["id"]}{src}', '']
    cust = v.get('customer_name') or '—'
    if v.get('_customer_id'):
        cust_line = f'{mark("customer_name")}Customer: {v["_customer_name"]} ✅'
        if v.get('customer_name') and core._company_key(v['customer_name']) != core._company_key(v['_customer_name']):
            cust_line += f'  (PO par: {v["customer_name"]})'
    else:
        cust_line = f'{mark("customer_name")}Customer: {cust}  ❗ customer list mein match nahi hua'
        if v.get('_customer_suggestions'):
            cust_line += '\n   Shayad: ' + ' | '.join(v['_customer_suggestions'][:3])
    lines.append(cust_line)
    if v.get('customer_gstin'):
        lines.append(f'{mark("customer_gstin")}GSTIN: {v["customer_gstin"]}')
    lines.append(f'{mark("po_number")}PO No: {v.get("po_number") or "—"}   |   '
                 f'{mark("po_date")}Date: {v.get("po_date") or "—"}')
    if v.get('quotation_ref'):
        lines.append(f'Ref: quotation {v["quotation_ref"]}')
    lines.append('')
    d = v.get('discount_percent') or 0
    sub = 0.0
    for i, it in enumerate(v.get('items') or [], 1):
        q, r = it.get('quantity'), it.get('rate')
        amt = (q or 0) * (r or 0)
        sub += amt
        spec = f' ({it["specification"]})' if it.get('specification') else ''
        lines.append(f'{mark(f"item {i}", "items")}{i}. {it["description"]}{spec} — {_q(q)} {it.get("unit") or ""} x '
                     f'{_rs(r) if r is not None else "—"} = {_rs(amt)}')
    if not v.get('items'):
        lines.append(f'{mark("items")}Items: —')
    if d:
        disc = round(sub * d / 100, 2)
        lines.append(f'{mark("discount_percent", "discount_amount")}Discount: {_q(d)}% (−{_rs(disc)})'
                     f'  → net rate proforma mein lagegi')
    net = round(sub * (1 - d / 100.0), 2)
    gst = v.get('gst_percent')
    lines.append(f'Net: {_rs(net)} + GST {_q(gst if gst is not None else core.GST_PERCENT)}%'
                 f'  =  {_rs(round(net * (1 + (gst if gst is not None else core.GST_PERCENT) / 100.0), 2))}')
    terms = [(f'{mark("price_basis")}Price', v.get('price_basis')),
             (f'{mark("payment_terms")}Payment', v.get('payment_terms')),
             (f'{mark("delivery_terms")}Delivery', v.get('delivery_terms'))]
    lines.append('')
    for label, val in terms:
        if val:
            lines.append(f'{label}: {val}')
    if flagged:
        lines += ['', '⚠️ Dhyan se check karein (scan se milayein):']
        for f, reasons in flagged.items():
            for r in reasons:
                lines.append(f'• {f}: {r}' if f != '*' else f'• {r}')
    problems = po.check(v)
    lines.append('')
    if row.get('error'):
        lines.append(f'❗ {row["error"]}')
    lines.append('Sudhaar:  po PD/9218  |  date 02-11-2026  |  rate 1380  |  qty 60  |  discount 3  |  customer Budhewal'
                 + ('  |  item 2 rate 500' if len(v.get('items') or []) > 1 else ''))
    if not v.get('_customer_id'):
        lines.append('Customer list mein nahi hai to:  ok new  (PO se naya customer ban jaayega)')
    if problems and not (problems == ['Customer set nahi hai.'] and v.get('customer_name')):
        lines.append('❗ ' + ' '.join(problems))
    lines.append('Sab sahi hai to:  ok   (ya: proforma bana do)      Chhodna ho to: cancel')
    return '\n'.join(lines)


# ── corrections ──────────────────────────────────────────────
_FIELD_RES = [
    (re.compile(r'^\s*(?:po\s*date|order\s*date|date|dated|tareekh|tarikh)\s*[:=\-]?\s*(\S.*)$', re.I), 'po_date', 'date'),
    (re.compile(r'^\s*(?:po|p\.o\.?|order)\s*(?:no\.?|number|num)?\s*[:=\-]?\s*(?!#)(\S.*)$', re.I), 'po_number', 'text'),
    (re.compile(r'^\s*(?:customer|party|client|buyer)\s*[:=\-]?\s*(\S.*)$', re.I), '_customer', 'text'),
    (re.compile(r'^\s*(?:gstin|gst\s*no\.?)\s*[:=\-]?\s*([0-9A-Za-z]{15})\s*$', re.I), 'customer_gstin', 'upper'),
    (re.compile(r'^\s*(?:discount|disc|less)\s*[:=\-]?\s*(\S.*)$', re.I), 'discount_percent', 'percent'),
    (re.compile(r'^\s*no\s+discount\s*$', re.I), 'discount_percent', 'zero'),
    (re.compile(r'^\s*gst\s*%?\s*[:=\-]?\s*(\d+(?:\.\d+)?)\s*%?\s*$', re.I), 'gst_percent', 'number'),
    (re.compile(r'^\s*(?:payment|pay)\s*[:=\-]?\s*(\S.*)$', re.I), 'payment_terms', 'text'),
    (re.compile(r'^\s*(?:delivery|dispatch)\s*[:=\-]?\s*(\S.*)$', re.I), 'delivery_terms', 'text'),
    (re.compile(r'^\s*(?:price\s*basis|price|basis)\s*[:=\-]?\s*(\S.*)$', re.I), 'price_basis', 'text'),
    (re.compile(r'^\s*(?:ref|reference|quotation\s*ref)\s*[:=\-]?\s*(\S.*)$', re.I), 'quotation_ref', 'text'),
]
_ITEM_RE = re.compile(r'^\s*(?:item\s*#?\s*(\d{1,3})\s*)?(rate|bhav|qty|quantity|unit|desc|description|name|'
                      r'spec|specification|drg|drawing)\s*[:=\-]?\s*(\S.*)$', re.I)
_REMOVE_RE = re.compile(r'^\s*(?:remove|hatao|delete)\s+item\s*#?\s*(\d{1,3})\s*$', re.I)
_ADD_RE = re.compile(r'^\s*(?:add\s+item|item\s+add|naya\s+item)\s*[:\-]?\s*(\S.*)$', re.I)


def _date(s):
    m = re.search(r'(\d{1,2})\s*[./\- ]\s*(\d{1,2})\s*[./\- ]\s*(\d{2,4})', s)
    if not m:
        return None
    d, mo, y = (int(x) for x in m.groups())
    if y < 100:
        y += 2000
    try:
        datetime(y, mo, d)
    except ValueError:
        return None
    return f'{d:02d}-{mo:02d}-{y}'


def parse_corrections(text, values):
    """-> (changes, notes) or None when the message isn't a correction.
    changes: list of (callable applying the change to values, field label)."""
    from app.assistant.parser import parse_item
    ops, notes = [], []
    n_items = len(values.get('items') or [])
    for line in [l for l in text.splitlines() if l.strip()]:
        m = _REMOVE_RE.match(line)
        if m:
            idx = int(m.group(1))
            if not 1 <= idx <= n_items:
                notes.append(f'Item {idx} nahi hai.')
                continue
            ops.append((lambda v, i=idx - 1: v['items'].pop(i), f'item {idx}'))
            continue
        m = _ADD_RE.match(line)
        if m:
            it = parse_item(m.group(1))
            if not it['item'] or not it['quantity'] or not it['rate']:
                notes.append('Naya item aise likhein:  add item 10 nos bearing 6205 @ 250')
                continue
            new = {'description': it['item'], 'specification': None, 'quantity': it['quantity'],
                   'unit': it['unit'] or core.DEFAULT_UNIT, 'rate': it['rate'], 'amount': None}
            ops.append((lambda v, x=new: v['items'].append(x), 'items'))
            continue
        m = _ITEM_RE.match(line)
        if m:
            idx = int(m.group(1)) if m.group(1) else (1 if n_items == 1 else None)
            what, val = m.group(2).lower(), m.group(3).strip()
            if idx is None:
                notes.append(f'Kaunsa item? Likhein:  item 2 {what} {val}')
                continue
            if not 1 <= idx <= n_items:
                notes.append(f'Item {idx} nahi hai (PO mein {n_items} item hain).')
                continue
            if what in ('rate', 'bhav', 'qty', 'quantity'):
                num = po._num(val)
                if num is None or num <= 0:
                    return None                       # e.g. "rate of grease": a normal bot command
                key = 'rate' if what in ('rate', 'bhav') else 'quantity'
                um = re.search(r'\b(' + _UNIT_WORDS + r')\b', val, re.I) if key == 'quantity' else None
                def apply(v, i=idx - 1, k=key, n=num, u=um.group(1).title() if um else None):
                    v['items'][i][k] = n
                    if u:
                        v['items'][i]['unit'] = u
                ops.append((apply, f'item {idx}'))
            else:
                key = {'unit': 'unit', 'desc': 'description', 'description': 'description', 'name': 'description'
                       }.get(what, 'specification')
                ops.append((lambda v, i=idx - 1, k=key, x=val[:300]: v['items'][i].__setitem__(k, x), f'item {idx}'))
            continue
        for rx, field, kind in _FIELD_RES:
            m = rx.match(line)
            if not m:
                continue
            raw = m.group(1).strip() if m.groups() else ''
            if kind == 'date':
                val = _date(raw)
                if not val:
                    notes.append(f'Date samajh nahi aayi: "{raw}". Aise likhein: date 02-11-2026')
                    break
            elif kind in ('number', 'percent'):
                val = po._num(raw)
                if val is None:
                    return None
                if kind == 'percent' and not 0 <= val < 100:
                    notes.append('Discount 0 se 99 % ke beech hona chahiye.')
                    break
            elif kind == 'zero':
                val = 0
            elif kind == 'upper':
                val = raw.upper()
            else:
                val = raw[:500]
            if field == 'discount_percent':
                def apply(v, x=val):
                    v['discount_percent'] = x or None
                    sub = sum((it.get('quantity') or 0) * (it.get('rate') or 0) for it in v.get('items') or [])
                    v['discount_amount'] = round(sub * x / 100, 2) if x else None
                ops.append((apply, 'discount_percent'))
            else:
                ops.append((lambda v, f=field, x=val: v.__setitem__(f, x), field))
            break
        else:
            return None
    return (ops, notes) if (ops or notes) else None


def _set_customer(values, ref):
    c = core.resolve_customer(ref)
    values['_customer_id'], values['_customer_name'] = c['id'], c['company_name']
    values.pop('_customer_suggestions', None)
    return c


def _new_customer(values):
    name = values.get('customer_name')
    if not name:
        raise AssistantError('PO mein customer ka naam nahi mila. Pehle likhein:  customer <naam>')
    try:
        c = core.create_customer({'company_name': name, 'address': values.get('customer_address') or '',
                                  'gstin': values.get('customer_gstin') or ''})
    except AssistantError as e:
        if e.code != 'customer_exists':
            raise
        c = e.detail['customer']
    values['_customer_id'], values['_customer_name'] = c['id'], c['company_name']
    values.pop('_customer_suggestions', None)
    return c


# ── convert ──────────────────────────────────────────────────
def convert(row, values, user, chat_key, attach_pdf):
    from app.assistant.bot import Reply, format_doc
    try:
        doc = po.to_proforma(row['id'], user['id'], values)
    except AssistantError as e:
        if e.code == 'already_converted':
            _forget(chat_key)
            return Reply('ℹ️ ' + e.message, ok=False, data=e.to_dict())
        return Reply('⚠️ Proforma nahi bani: ' + e.message, ok=False, data=e.to_dict())
    _forget(chat_key)
    tokens.remember(chat_key, PROFORMA, doc['id'])
    txt = format_doc(doc, f"✅ Proforma {doc['number']} ban gayi (PO #{row['id']}"
                          + (f", PO No. {values['po_number']}" if values.get('po_number') else '') + ') — Draft')
    if values.get('discount_percent'):
        d = values['discount_percent']
        txt += '\n\n' + '\n'.join(f"Rate: {core._fmt_num(it['rate'])} − {core._fmt_num(d)}% = {core._fmt_num(po.net_rate(it['rate'], d))}"
                                for it in values.get('items') or [] if it.get('rate'))
    if not attach_pdf:
        return Reply(txt, data={'document': doc, 'purchase_order_id': row['id']})
    pdf, name = core.render_pdf(PROFORMA, doc['id'])
    return Reply(txt, pdf=pdf, pdf_name=name, data={'document': doc, 'purchase_order_id': row['id']})


def handle_pending(text, user, chat_key, attach_pdf=True):
    """Reply for a message about the chat's pending PO, else None."""
    from app.assistant.bot import Reply
    row, since = pending(chat_key)
    if row is None:
        return None
    values = po.values_of(row)

    if _CANCEL_RE.match(text):
        po.set_status(row['id'], po.STATUS_DISMISSED)
        _forget(chat_key)
        return Reply(f'❌ PO #{row["id"]} chhod diya. Wapas kholna ho to:  po #{row["id"]}')
    if _SHOW_RE.match(text):
        return Reply(summary(row, values), data={'purchase_order': po.public(row)})

    make = _MAKE_RE.match(text)
    if make and _ISKO_RE.match(text):
        # "isko proforma bana do" right after making a quotation means that quotation.
        _, last_id, last_ts = tokens.recall_full(chat_key)
        lt = _parse_ts(last_ts)
        if last_id and lt and since and lt > since:
            return None
    ok = _OK_RE.match(text)
    if make or ok:
        arg = ok.group(1).strip() if ok else ''
        if re.fullmatch(r'(?:proforma|performa|pi)?\s*(?:bana\s*do|banao|banado)?', arg, re.I):
            arg = ''
        try:
            if arg.lower() in ('new', 'naya', 'new customer', 'naya customer'):
                _new_customer(values)
            elif arg:
                _set_customer(values, arg)
        except AssistantError as e:
            return Reply('⚠️ ' + e.message + '\nLikhein:  ok <poora customer naam>   ya   ok new', ok=False)
        po.save_draft(row['id'], values)
        if not values.get('_customer_id'):
            msg = 'Customer kaun hai? Likhein:  ok <customer naam>'
            if values.get('customer_name'):
                msg += f'\nYa PO wale naam se naya customer banana ho ("{values["customer_name"]}"):  ok new'
            return Reply(msg, ok=False)
        return convert(row, values, user, chat_key, attach_pdf)

    parsed = parse_corrections(text, values)
    if parsed is None:
        return None
    ops, notes = parsed
    corrected = set(values.get('_corrected') or [])
    for apply, label in ops:
        if label == '_customer':
            continue
        apply(values)
        corrected.add(label)
    for apply, label in ops:
        if label == '_customer':
            holder = {}
            apply(holder)
            try:
                _set_customer(values, holder['_customer'])
                corrected.add('customer_name')
            except AssistantError as e:
                notes.append('⚠️ ' + e.message + '  (ya:  ok new)')
    values['_corrected'] = sorted(corrected)
    po.save_draft(row['id'], values)
    out = summary(row, values, f'✏️ Update ho gaya — PO #{row["id"]}:')
    if notes:
        out = '\n'.join(notes) + '\n\n' + out
    return Reply(out, data={'purchase_order': po.public(po.get(row['id']))})


# ── lookups ──────────────────────────────────────────────────
def _status_label(s):
    return {'extracted': 'naya', 'failed': 'padh nahi paya', 'converted': 'proforma bani',
            'dismissed': 'chhoda'}.get(s, s)


def _open(row, chat_key):
    from app.assistant.bot import Reply
    if row['status'] == po.STATUS_CONVERTED and row.get('proforma_id'):
        try:
            doc = core.get_document(PROFORMA, row['proforma_id'])
            return Reply(f'PO #{row["id"]} ki proforma ban chuki hai: {doc["number"]}.\nPDF:  {doc["number"]} pdf',
                         data={'purchase_order': po.public(row), 'document': doc})
        except AssistantError:
            pass
    if row['status'] not in po.OPEN_STATUSES:
        po.set_status(row['id'], po.STATUS_EXTRACTED)       # reopen a dismissed / orphaned PO
        row = po.get(row['id'])
    remember(chat_key, row['id'])
    return Reply(summary(row), data={'purchase_order': po.public(row)})


def handle_command(text, user, chat_key):
    """'purchase orders' / 'budhewal po' / 'po #12' -> Reply, else None."""
    from app.assistant.bot import Reply
    if '\n' in text.strip():
        return None
    if _LIST_RE.match(text):
        rows = po.list_pos(limit=10)
        if not rows:
            return Reply('Abhi koi purchase order nahi aaya. DocVault se P.O. tag wale documents yahan aate hain.')
        out = ['Purchase Orders (latest):']
        for r in rows:
            v = po.values_of(r)
            out.append(f"• #{r['id']} | {v.get('_customer_name') or v.get('customer_name') or '-'} | "
                       f"PO {v.get('po_number') or '-'} | {_status_label(r['status'])}")
        out.append('\nKholne ke liye:  po #<number>')
        return Reply('\n'.join(out), data={'purchase_orders': [po.public(r) for r in rows]})
    m = _OPEN_RE.match(text)
    if m:
        row = po.get(m.group(1))
        if row is None:
            return Reply(f'PO #{m.group(1)} nahi mila.', ok=False)
        return _open(row, chat_key)
    m = _FIND_RE.match(text) or _FIND2_RE.match(text)
    if m:
        name = re.sub(r'(?i)\b(?:ka|ki|ke|wala|vala|the|latest|last|naya)\b', ' ', m.group('name')).strip()
        if len(name) < 3:
            return None
        rows = po.list_pos(q=name, limit=10)
        if not rows:
            return Reply(f'"{name}" ka koi purchase order nahi mila. Saare dekhne ke liye:  purchase orders', ok=False)
        open_rows = [r for r in rows if r['status'] in po.OPEN_STATUSES]
        if len(open_rows) == 1 or (len(rows) == 1):
            return _open((open_rows or rows)[0], chat_key)
        out = [f'"{name}" ke {len(rows)} PO mile:']
        for r in rows:
            v = po.values_of(r)
            out.append(f"• #{r['id']} | PO {v.get('po_number') or '-'} | {v.get('po_date') or '-'} | {_status_label(r['status'])}")
        out.append('\nKholne ke liye:  po #<number>')
        return Reply('\n'.join(out), data={'purchase_orders': [po.public(r) for r in rows]})
    return None


def notify_text(row):
    return summary(row)
