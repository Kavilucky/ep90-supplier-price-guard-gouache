"""Сверка прайсов. Денежные значения храним в копейках."""
import csv
import io
import re
import sqlite3
import uuid
from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path


def money(value):
    text = str(value).strip().replace('\u00a0', ' ').replace('\u202f', ' ')
    if not re.fullmatch(r'(?:\d+|\d{1,3}(?: \d{3})+)(?:[.,]\d{1,2})?', text):
        raise ValueError('Некорректная цена: ' + text)
    amount = int(Decimal(text.replace(' ', '').replace(',', '.')) * 100)
    if not 0 < amount <= 100_000_000_000:
        raise ValueError('Цена вне допустимого диапазона')
    return amount


def rub(amount):
    return f'{amount/100:,.2f}'.replace(',', ' ').removesuffix('.00') + ' ₽'


def rows(data, filename):
    if len(data) > 2_000_000:
        raise ValueError('Файл больше 2 МБ')
    if filename.lower().endswith('.xlsx'):
        import openpyxl
        from zipfile import ZipFile
        with ZipFile(io.BytesIO(data)) as archive:
            if sum(i.file_size for i in archive.infolist()) > 20_000_000:
                raise ValueError('Слишком большой Excel')
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False)
        try:
            yield from book.worksheets[0].iter_rows(values_only=True)
        finally:
            book.close()
    elif filename.lower().endswith('.csv'):
        text = data.decode('utf-8-sig')
        if not text.strip():
            raise ValueError('Пустой CSV')
        sep = ';' if ';' in text.splitlines()[0] else ','
        yield from csv.reader(io.StringIO(text), delimiter=sep, strict=True)
    else:
        raise ValueError('Нужен CSV или XLSX')


def parse(data, filename, base=False):
    stream = rows(data, filename)
    header = [' '.join(str(v).casefold().split()) for v in next(stream, [])]
    keys = ['артикул', 'цена закупки'] + (['цена сайта'] if base else [])
    if any(header.count(k) != 1 for k in keys):
        raise ValueError('Нужны уникальные заголовки: ' + ', '.join(keys))
    indexes = [header.index(k) for k in keys]
    result = {}
    for line, row in enumerate(stream, 2):
        if line > 5001:
            raise ValueError('Максимум 5000 строк')
        if not any(v is not None and str(v).strip() for v in row):
            continue
        if len(row) <= max(indexes):
            raise ValueError(f'Строка {line}: нет значения')
        sku = str(row[indexes[0]]).strip()
        if not re.fullmatch(r'[\w.-]{1,64}', sku) or sku in result:
            raise ValueError(f'Строка {line}: пустой, повторный или неверный артикул')
        result[sku] = tuple(money(row[i]) for i in indexes[1:])
    if not result:
        raise ValueError('Пустой прайс')
    return result


class Store:
    def __init__(self, location):
        self.pg = str(location).startswith(('postgres://', 'postgresql://'))
        if self.pg:
            import psycopg
            self.db = psycopg.connect(location)
        else:
            self.db = sqlite3.connect(location, timeout=20)
        with self.tx():
            self.query('CREATE TABLE IF NOT EXISTS items (sku TEXT PRIMARY KEY, cost BIGINT, retail BIGINT)')
            self.query('CREATE TABLE IF NOT EXISTS offers (id TEXT PRIMARY KEY, sku TEXT, cost BIGINT, retail BIGINT, status TEXT)')
            self.query('CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY)')
            self.query('CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, message TEXT, button TEXT)')

    def query(self, sql, args=()):
        return self.db.execute(sql.replace('?', '%s') if self.pg else sql, args)

    @contextmanager
    def tx(self):
        if self.pg:
            with self.db.transaction():
                self.query('LOCK TABLE items IN EXCLUSIVE MODE')
                yield
        else:
            with self.db:
                self.query('BEGIN IMMEDIATE')
                yield

    def seed(self, base):
        with self.tx():
            for sku, (cost, retail) in base.items():
                self.query('INSERT INTO items VALUES (?,?,?) ON CONFLICT (sku) DO NOTHING',
                           (sku, cost, retail))

    def check(self, values, source, notify=False):
        alerts = []
        with self.tx():
            if not self.query('INSERT INTO receipts VALUES (?) ON CONFLICT DO NOTHING', (source,)).rowcount:
                return []
            for sku, (cost,) in values.items():
                item = self.query('SELECT cost,retail FROM items WHERE sku=?', (sku,)).fetchone()
                if not item:
                    raise ValueError('Неизвестный артикул: ' + sku)
                old, site = item
                previous = self.query("SELECT id,cost FROM offers WHERE sku=? AND status='pending'", (sku,)).fetchone()
                if previous and previous[1] == cost:
                    continue
                self.query("UPDATE offers SET status='replaced' WHERE sku=? AND status='pending'", (sku,))
                if cost * 100 <= old * 105:
                    continue
                pct = (Decimal(cost-old)*100/old).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
                # Рост вдвое и выше требует исправленного файла, кнопки нет.
                blocked = cost >= 2*old
                retail = cost + 15000
                key = uuid.uuid4().hex
                status = 'blocked' if blocked else 'pending'
                self.query('INSERT INTO offers VALUES (?,?,?,?,?)', (key, sku, cost, retail, status))
                msg = f'{sku} · {rub(old)} → {rub(cost)} (+{pct}%). На сайте {rub(site)}. '
                msg += 'Стоп, проверь. Запросите исправленный прайс.' if blocked else f'Предложение: {rub(retail)}.'
                button = key if not blocked else None
                alerts.append((button, msg))
                if notify:
                    self.query('INSERT INTO outbox VALUES (?,?,?)', (key, msg, button))
        return alerts

    def approve(self, key, update=None):
        with self.tx():
            row = self.query('SELECT sku,cost,retail,status FROM offers WHERE id=?', (key,)).fetchone()
            if not row or row[3] != 'pending':
                return 'Предложение недоступно'
            sku, cost, retail, _ = row
            previous = self.query('SELECT retail FROM items WHERE sku=?', (sku,)).fetchone()[0]
            if update:
                update(key, sku, previous, retail)
            self.query('UPDATE items SET cost=?,retail=? WHERE sku=?', (cost, retail, sku))
            self.query("UPDATE offers SET status='approved' WHERE id=?", (key,))
            return f'{sku} · подтверждено {rub(retail)}'

    def invalidate(self):
        # Один поставщик. После отклонённого файла старые кнопки опасны.
        with self.tx():
            self.query("UPDATE offers SET status='replaced' WHERE status='pending'")

    def send_pending(self, send):
        with self.tx():
            for key, msg, button in self.query('SELECT id,message,button FROM outbox').fetchall():
                if button and not self.query("SELECT id FROM offers WHERE id=? AND status='pending'", (key,)).fetchone():
                    self.query('DELETE FROM outbox WHERE id=?', (key,))
                    continue
                send(button, msg)
                self.query('DELETE FROM outbox WHERE id=?', (key,))

    def catalog(self):
        return self.query('SELECT sku,cost,retail FROM items ORDER BY sku').fetchall()


def read(name, base=False):
    return parse(Path(name).read_bytes(), name, base)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['check', 'approve', 'show'])
    parser.add_argument('value', nargs='?')
    args = parser.parse_args()
    store = Store('demo.sqlite')
    store.seed(read('catalog.csv', True))
    if args.action == 'check':
        for key, msg in store.check(read(args.value), uuid.uuid4().hex):
            print(msg, key or '')
    elif args.action == 'approve':
        print(store.approve(args.value))
    for sku, cost, retail in store.catalog():
        print(sku, 'Закупка', rub(cost), 'Розница', rub(retail))
