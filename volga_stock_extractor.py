"""VOLGA TradeDealer stock -> stock_staging -> apply_stock_snapshot.
Default: read-only dry run. Use --upload explicitly to write to Supabase.
Discovers public website configuration and model aliases; never prints tokens.
"""
import argparse
from datetime import datetime, timezone
import http.cookiejar
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

SITE = 'https://volga.auto'
MSK = ZoneInfo('Europe/Moscow')
BRAND = 'volga'


class Transport:
    def __init__(self):
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def request(self, url, *, method='GET', body=None, headers=None, retry=True):
        payload = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        # Supabase secret keys reject browser User-Agents. Never send website
        # Origin/Referer or website cookies to the database API.
        database_request = bool(headers and 'apikey' in headers)
        h = ({'User-Agent': 'volga-stock-extractor/1.1', 'Accept': 'application/json'}
             if database_request else
             {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json, text/html',
              'Origin': SITE, 'Referer': SITE + '/cars/'})
        h.update(headers or {})
        if payload is not None:
            h['Content-Type'] = 'application/json'
        # Do not retry mutations blindly (especially RPC).
        for attempt in range(4 if retry and method == 'GET' else 1):
            try:
                with self.opener.open(urllib.request.Request(url, data=payload, headers=h, method=method), timeout=45) as r:
                    raw = r.read().decode('utf-8')
                    return json.loads(raw) if raw and 'json' in r.headers.get('Content-Type', '') else raw
            except urllib.error.HTTPError as e:
                if e.code not in (429, 500, 502, 503, 504) or attempt == 3 or method != 'GET':
                    raise RuntimeError(f'HTTP {e.code} during {method}; credentials and response omitted') from None
            except (urllib.error.URLError, TimeoutError):
                if attempt == 3 or method != 'GET':
                    raise RuntimeError(f'Network failure during {method}; URL omitted') from None
            time.sleep(2 ** (attempt + 1))
        raise RuntimeError('Request exhausted')


def discover(t):
    html = t.request(SITE + '/cars/')
    loader_urls = re.findall(r'https://script\.tradedealer\.ru/script/[A-Za-z0-9_-]+', html)
    if not loader_urls:
        raise RuntimeError('TradeDealer loader not found')
    loader = t.request(loader_urls[-1])
    bundles = re.findall(r'https://[^"\s]+/main\.js', loader)
    if not bundles or not (urllib.parse.urlparse(bundles[0]).scheme == 'https' and
                       (urllib.parse.urlparse(bundles[0]).hostname.endswith('.tradedealer.ru') or
                        urllib.parse.urlparse(bundles[0]).hostname == 'fecdn.tradedealer.net')):
        raise RuntimeError('Expected TradeDealer main bundle not found')
    js = t.request(bundles[0])
    for match in re.finditer(r'\{"PRODUCT_ID"\s*:', js):
        try:
            cfg, _ = json.JSONDecoder().raw_decode(js[match.start():])
        except json.JSONDecodeError:
            continue
        if cfg.get('THEME') == 'volga' and cfg.get('API_TOKEN') and cfg.get('PRODUCT_HASH'):
            if cfg.get('BACKEND_URL') != 'https://locator-backend.tradedealer.ru':
                raise RuntimeError('Unexpected backend; review before use')
            return cfg
    raise RuntimeError('VOLGA public configuration not found')


def api(t, cfg, page=1, model=None):
    params = {'brands[]': BRAND, 'carType': 'new', 'gens': 1, 'page': page, 'limit': 100,
              'order': 'photo', 'reversed': 'false', '_version': 'desktop',
              '_token': cfg['API_TOKEN'], '_tokenProduct': cfg['PRODUCT_HASH']}
    if model:
        params['models[]'] = model
    d = t.request(cfg['BACKEND_URL'] + '/filter?' + urllib.parse.urlencode(params))
    if not isinstance(d, dict) or not isinstance(d.get('list'), list) or not isinstance(d.get('total'), int):
        raise RuntimeError('Unexpected filter response schema')
    return d


def catalogue(t, cfg):
    d = api(t, cfg)
    if d.get('mode') != 'models' or d['total'] != len(d['list']):
        raise RuntimeError('Model catalogue incomplete or mode changed')
    counts = {}
    for m in d['list']:
        alias, count = m.get('alias'), m.get('count')
        if not alias or not isinstance(count, int) or count < 0 or alias in counts:
            raise RuntimeError('Invalid model catalogue')
        counts[alias] = count
    if not counts or sum(counts.values()) == 0:
        raise RuntimeError('Empty catalogue: snapshot will not be applied')
    return counts


def collect(t, cfg):
    expected = catalogue(t, cfg)
    cars = {}
    for alias, total in expected.items():
        seen = {}
        page = 1
        while len(seen) < total:
            if page > 500:
                raise RuntimeError('Pagination limit reached')
            d = api(t, cfg, page, alias)
            if d.get('mode') != 'cars' or d['total'] != total or not d['list']:
                raise RuntimeError(f'{alias}: incomplete or changing snapshot; no upload')
            before = len(seen)
            for c in d['list']:
                cid = c.get('id')
                if cid is None or (c.get('brand') or {}).get('alias') != BRAND or c.get('used'):
                    raise RuntimeError('Unexpected vehicle identity/brand/type')
                if (c.get('generation') or {}).get('alias') != alias and (c.get('model') or {}).get('alias') != alias:
                    raise RuntimeError('Vehicle outside requested model/generation')
                seen[str(cid)] = c
            if len(seen) == before or len(seen) > total:
                raise RuntimeError(f'{alias}: pagination did not produce expected unique cars')
            page += 1
            time.sleep(0.3)
        for cid, c in seen.items():
            if cid in cars:
                raise RuntimeError('Duplicate car across model groups; no upload')
            cars[cid] = c
        print(f'{alias}: {len(seen)} / {total}', flush=True)
    if catalogue(t, cfg) != expected:
        raise RuntimeError('Catalogue changed during collection; retry a new dry run')
    return list(cars.values())


def num(v, integer=False):
    if v is None or v == '':
        return None
    return int(v) if integer else float(v)


def day(v):
    if not v:
        return None
    return datetime.fromisoformat(v.replace('Z', '+00:00')).date().isoformat()


def row(c, snapshot):
    m, cp, mod = c.get('model') or {}, c.get('complectation') or {}, c.get('modification') or {}
    e, tr, drive = mod.get('engine') or {}, mod.get('transmission') or {}, mod.get('drivetrainStructured') or {}
    co = c.get('company') or {}
    city, loc = co.get('city') or {}, co.get('location') or {}
    body = mod.get('body') or {}
    color, interior = c.get('color') or {}, c.get('interior') or {}
    pub = day(c.get('publishedAt'))
    r = dict(brand=BRAND, car_id=str(c['id']), snapshot_date=snapshot,
        vin=c.get('vin') or None, vin_full=c.get('vin_full') or None,
        year=num(c.get('year'), True), prod_date=day(c.get('prodDate')), published_at=pub,
        days_on_stock=(datetime.fromisoformat(snapshot)-datetime.fromisoformat(pub)).days if pub else None,
        status=c.get('status'), model=m.get('title') or m.get('titleRus'), model_alias=m.get('alias'),
        complectation=cp.get('titleRus') or cp.get('title') or c.get('complectationTitle'), complectation_code=cp.get('mcode'),
        engine_volume=num(e.get('volume')), engine_power=num(e.get('power') or e.get('maxPower'), True), engine=e.get('title'),
        transmission_type=tr.get('type'), drive_type=drive.get('title'), body_type=body.get('title') if isinstance(body,dict) else body,
        color=color.get('title') or color.get('titleRus'), color_interior=interior.get('title') if isinstance(interior,dict) else None,
        price_base=num(c.get('price'),True), price_special=num(c.get('specialPrice'),True),
        price_tradein=num((c.get('specials') or {}).get('tradein'),True),
        dealer_id=str(co['id']) if co.get('id') is not None else None, dealer_name=co.get('commerceTitle'),
        dealer_address=co.get('address'), dealer_city=city.get('titleWithoutSpaces') or city.get('title'),dealer_city_alias=city.get('alias'),
        dealer_lat=num(loc.get('lat')),dealer_lon=num(loc.get('lon')),dealer_phone=None,
        parallel_import=bool(c.get('parallelImport')),mileage_km=num(c.get('run'),True),is_used=bool(c.get('used')))
    for field, source in [('discount_tradein','tradeinDiscount'),('discount_credit','creditDiscount'),
                          ('discount_equipment','equipmentDiscount'),('discount_color','colorPrice'),
                          ('discount_insurance','insuranceDiscount'),('discount_max','maxDiscounts')]:
        r[field] = num(c.get(source),True)
    for k in ('model','complectation','dealer_name','dealer_city','year','price_base','engine_power','engine_volume','drive_type','transmission_type'):
        if r[k] is None or r[k] == '' or (k == 'price_base' and r[k] <= 0):
            raise RuntimeError(f'Missing required source field: {k}; no upload')
    return r


class Database:
    def __init__(self, t):
        self.t = Transport()  # Separate cookie jar from the public website.
        base = os.environ['SUPABASE_URL'].strip().rstrip('/')
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme != 'https' or not parsed.hostname or not parsed.hostname.endswith('.supabase.co'):
            raise RuntimeError('Expected HTTPS Supabase project endpoint')
        self.url = base + '/rest/v1/'
        key = os.environ['SUPABASE_SERVICE_ROLE_KEY'].strip()
        if not key:
            raise RuntimeError('Missing Supabase backend key')
        self.headers = {'apikey':key, 'Prefer':'return=minimal'}
        # Legacy service_role keys are JWTs; modern sb_secret keys go in apikey.
        if key.startswith('eyJ'):
            self.headers['Authorization'] = 'Bearer ' + key

    def call(self, path, method='GET', body=None, prefer=None):
        h = dict(self.headers)
        if prefer:
            h['Prefer'] = prefer
        return self.t.request(self.url+path,method=method,body=body,headers=h)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--upload', action='store_true')
    p.add_argument('--output', default='volga_stock.json')
    args = p.parse_args()
    snapshot = datetime.now(MSK).date().isoformat()
    t = Transport()
    db, rid, started = None, None, time.monotonic()
    try:
        if args.upload:
            db = Database(t)
            rid = str(uuid.uuid4())
            db.call('parsing_runs','POST',dict(run_id=rid,brand=BRAND,started_at=datetime.now(timezone.utc).isoformat(),status='running'))
        cfg = discover(t)
        cars = collect(t,cfg)
        rows = [row(c,snapshot) for c in cars]
        if datetime.now(MSK).date().isoformat() != snapshot:
            raise RuntimeError('Collection crossed Moscow date boundary; no upload')
        Path(args.output).write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
        print(f'Validated {len(rows)} unique VOLGA cars; date {snapshot}',flush=True)
        if not args.upload:
            print('Dry run complete: no database writes')
            return 0
        # Extra guard because current shared RPC only warns about a large drop.
        # Fetch all active IDs with explicit pagination, without relying on REST's 1000-row default.
        active_count, offset = 0, 0
        while True:
            part = db.call(f'stock_cars?brand=eq.volga&is_active=eq.true&select=car_id&order=car_id&limit=1000&offset={offset}')
            active_count += len(part)
            if len(part)<1000:
                break
            offset += 1000
        if active_count and len(rows)<active_count*0.5:
            raise RuntimeError('Snapshot below 50% of active VOLGA stock; no apply')
        db.call('stock_staging?brand=eq.volga','DELETE')
        for i in range(0,len(rows),200):
            db.call('stock_staging?on_conflict=brand,car_id','POST',rows[i:i+200],prefer='resolution=merge-duplicates,return=minimal')
        result = db.call('rpc/apply_stock_snapshot','POST',dict(p_brand=BRAND,p_snapshot_date=snapshot))
        if not isinstance(result,dict) or result.get('ok') is not True:
            raise RuntimeError('Snapshot RPC did not return ok=true')
        db.call('parsing_runs?run_id=eq.'+rid,'PATCH',dict(status='success',finished_at=datetime.now(timezone.utc).isoformat(),
            rows_total=len(rows),rows_inserted=len(rows),
            duration_sec=int(time.monotonic()-started),error_message=result.get('note') or None))
        print(json.dumps({k:result.get(k) for k in ('arrived','updated_active','returned_from_pending','new_after_removed','moved_to_pending','finally_removed')},ensure_ascii=False))
        return 0
    except Exception as exc:
        # Safe fixed errors; never print token-bearing request URLs or raw responses.
        message = str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__
        print('FAILED: '+message,file=sys.stderr)
        if db and rid:
            try:
                db.call('parsing_runs?run_id=eq.'+rid,'PATCH',dict(status='failed',finished_at=datetime.now(timezone.utc).isoformat(),error_message=message,duration_sec=int(time.monotonic()-started)))
            except Exception:
                print('Could not finish parsing_runs entry',file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
