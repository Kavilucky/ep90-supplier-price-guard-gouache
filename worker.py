"""Один запуск проверки по запросу n8n. Только для одного поставщика и одного владельца."""
import email
import hmac
import imaplib
import json
import os
from email import policy
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib import request
from urllib.error import HTTPError
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError
from csv import Error as CsvError

from prices import Store, parse, read

env = os.environ


def post(url, payload, headers=None):
    if not url.startswith('https://'):
        raise ValueError('Нужен HTTPS')
    headers = {'Content-Type': 'application/json', **(headers or {})}
    req = request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    with request.urlopen(req, timeout=10) as response:
        return json.loads(response.read(1000000))


def telegram(method, **payload):
    result = post('https://api.telegram.org/bot' + env['BOT_TOKEN'] + '/' + method, payload)
    if not result.get('ok'):
        raise RuntimeError('Ошибка Telegram')
    return result['result']


def send(button, text):
    payload = dict(chat_id=int(env['OWNER_ID']), text=text)
    if button:
        payload['reply_markup'] = {'inline_keyboard': [[{'text': 'Подтвердить', 'callback_data': button}]]}
    telegram('sendMessage', **payload)


def update(key, sku, old, new):
    if not env.get('SHOP_URL'):
        return
    reply = post(env['SHOP_URL'], {'sku': sku, 'old_kopecks': old, 'new_kopecks': new},
                 {'Authorization': 'Bearer ' + env['SHOP_TOKEN'], 'Idempotency-Key': key})
    if reply.get('updated') is not True:
        raise RuntimeError('Магазин не подтвердил обновление')


def mail(store):
    with imaplib.IMAP4_SSL(env['IMAP_HOST'], timeout=12) as box:
        box.login(env['IMAP_USER'], env['IMAP_PASSWORD'])
        box.select('INBOX')
        uidvalidity = box.response('UIDVALIDITY')[1][0].decode()
        state, data = box.uid('search', None, 'UNSEEN', 'FROM', '"' + env['SUPPLIER_EMAIL'] + '"')
        if state != 'OK':
            raise RuntimeError('Ошибка поиска')
        for uid in data[0].split():
            state, parts = box.uid('fetch', uid, '(BODY.PEEK[])')
            if state != 'OK':
                raise RuntimeError('Ошибка чтения письма')
            msg = email.message_from_bytes(parts[0][1], policy=policy.default)
            addresses = msg['From'].addresses
            if len(addresses) != 1 or addresses[0].addr_spec.casefold() != env['SUPPLIER_EMAIL'].casefold():
                continue
            attachments = [p for p in msg.iter_attachments()
                           if (p.get_filename() or '').lower().endswith(('.csv', '.xlsx'))]
            if len(attachments) != 1:
                store.invalidate()
                send(None, 'Проверьте письмо: нужен один файл прайса.')
            else:
                part = attachments[0]
                try:
                    values = parse(part.get_payload(decode=True), part.get_filename())
                    store.check(values, 'mail:' + uidvalidity + ':' + uid.decode(), notify=True)
                except (ValueError, BadZipFile, KeyError, ParseError, CsvError, IndexError) as error:
                    store.invalidate()
                    send(None, 'Прайс отклонён. ' + str(error)[:300])
            box.uid('store', uid, '+FLAGS', '(\\Seen)')


def decisions(store):
    updates = telegram('getUpdates', offset=decisions.offset, allowed_updates=['callback_query'], timeout=0)
    for item in updates:
        callback = item.get('callback_query')
        if callback and str(callback['from']['id']) == env['OWNER_ID']:
            result = store.approve(callback.get('data'), update)
            if not env.get('SHOP_URL'):
                result += ' · Только в тестовом каталоге'
            try:
                telegram('answerCallbackQuery', callback_query_id=callback['id'], text=result)
            except HTTPError as error:
                if error.code != 400:
                    raise
                # Telegram отклоняет ответ на просроченную кнопку.
                send(None, result)
        decisions.offset = item['update_id'] + 1


decisions.offset = 0


def tick():
    store = Store(env['DATABASE_URL'])
    try:
        store.seed(read('catalog.csv', True))
        mail(store)
        store.send_pending(send)
        decisions(store)
    finally:
        store.db.close()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        token = env.get('WORKER_TOKEN')
        if not token or not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + token):
            self.send_error(403)
            return
        if self.path != '/tick':
            self.send_error(404)
            return
        try:
            tick()
        except Exception as error:
            print('Сбой проверки:', type(error).__name__)
            self.send_error(502)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(b'{"ok":true}')


if __name__ == '__main__':
    HTTPServer(('0.0.0.0', 8090), Handler).serve_forever()
