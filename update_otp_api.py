#!/usr/bin/env python3
"""
KPI Transit - actualiza data.csv, hours.csv y status.json directamente desde la API
de datos abiertos de Winnipeg (dataset gp3k-am4u), sin descargar archivos.

La API solo conserva una ventana movil de ~44 dias. Por eso:
  - Los meses cuyo dia 1 todavia esta dentro de la ventana se recalculan completos desde la API.
  - Los meses anteriores se conservan tal como estan en data.csv / hours.csv (historico).

A tiempo = desviacion entre -300 y +60 segundos (negativo = tarde, positivo = adelantado).
Uso:  python update_otp_api.py [--dir .] [--dry-run]
Opcional: variable de entorno SOCRATA_APP_TOKEN para evitar limites de uso.
"""
import argparse, csv, datetime as dt, json, os, sys, time, urllib.parse, urllib.request

BASE = 'https://data.winnipeg.ca/resource/gp3k-am4u.json'
EXCLUDED = {'211'}
ONTIME = "sum(case(deviation between -300 and 60,1,true,0))"


def soql(params, tries=5):
    url = BASE + '?' + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    req = urllib.request.Request(url, headers={'Accept': 'application/json'})
    tok = os.environ.get('SOCRATA_APP_TOKEN')
    if tok:
        req.add_header('X-App-Token', tok)
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.load(r)
        except Exception as e:
            if i == tries - 1:
                raise
            print('  reintento (%s)' % e, file=sys.stderr)
            time.sleep(10 * (i + 1))


def paged(params):
    out, off = [], 0
    while True:
        p = dict(params); p['$limit'] = 50000; p['$offset'] = off
        rows = soql(p)
        out += rows
        if len(rows) < 50000:
            return out
        off += 50000


def next_month(y, m):
    return (y + 1, 1) if m == 12 else (y, m + 1)


def clean(s):
    return s.replace(',', ' ')


def main():
    a = argparse.ArgumentParser()
    a.add_argument('--dir', default='.')
    a.add_argument('--dry-run', action='store_true')
    o = a.parse_args()
    pd_, ph_ = os.path.join(o.dir, 'data.csv'), os.path.join(o.dir, 'hours.csv')

    rng = soql({'$select': 'min(scheduled_time) as a,max(scheduled_time) as b'})[0]
    wmin = dt.datetime.fromisoformat(rng['a']).date()
    wmax = dt.datetime.fromisoformat(rng['b'])
    print('Ventana de la API: %s -> %s' % (wmin, wmax))

    stops = list(csv.DictReader(open(pd_, encoding='utf-8'))) if os.path.exists(pd_) else []
    hours = list(csv.DictReader(open(ph_, encoding='utf-8'))) if os.path.exists(ph_) else []
    have = {r['month'] for r in stops} | {r['month'] for r in hours}

    # meses a recalcular: desde el mes de wmin (si su dia 1 esta en la ventana) hasta el mes de wmax
    live, (y, m) = [], (wmin.year, wmin.month)
    while (y, m) <= (wmax.year, wmax.month):
        ms = dt.date(y, m, 1)
        key = '%d-%02d' % (y, m)
        if ms >= wmin or key not in have:
            live.append((y, m))
        y, m = next_month(y, m)
    print('Meses recalculados desde la API:', ['%d-%02d' % x for x in live], '| meses historicos conservados:', sorted(have - {'%d-%02d' % x for x in live}))
    if not live:
        print('Nada que actualizar.'); return

    latlon = {}
    for r in stops:
        latlon.setdefault(r['stop'], (r['lat'], r['lon']))

    def coords(stop):
        if stop not in latlon:
            r = soql({'$select': 'location', '$where': "stop_number='%s'" % stop, '$limit': 1})
            c = r[0]['location']['coordinates'] if r and r[0].get('location') else (None, None)
            latlon[stop] = ('%.5f' % c[1], '%.5f' % c[0]) if c[0] is not None else ('', '')
        return latlon[stop]

    keys = {'%d-%02d' % x for x in live}
    stops = [r for r in stops if r['month'] not in keys]
    hours = [r for r in hours if r['month'] not in keys]
    total = 0
    for (y, m) in live:
        key = '%d-%02d' % (y, m)
        ny, nm = next_month(y, m)
        w = "route_number!='211' and scheduled_time>='%d-%02d-01T00:00:00' and scheduled_time<'%d-%02d-01T00:00:00'" % (y, m, ny, nm)
        s = paged({'$select': 'route_number,route_destination,stop_number,count(*) as n,%s as ot' % ONTIME, '$where': w,
                   '$group': 'route_number,route_destination,stop_number', '$order': 'route_number,route_destination,stop_number'})
        for r in s:
            if r['route_number'] in EXCLUDED: continue
            lat, lon = coords(r['stop_number'])
            stops.append({'route': r['route_number'], 'dest': clean(r['route_destination']), 'stop': r['stop_number'],
                          'lat': lat, 'lon': lon, 'month': key, 'n': r['n'], 'ontime': r['ot']})
        h = paged({'$select': 'route_number,route_destination,day_type,date_extract_hh(scheduled_time) as h,count(*) as n,%s as ot' % ONTIME,
                   '$where': w, '$group': 'route_number,route_destination,day_type,h', '$order': 'route_number,route_destination,day_type,h'})
        for r in h:
            if r['route_number'] in EXCLUDED: continue
            hours.append({'route': r['route_number'], 'dest': clean(r['route_destination']), 'month': key,
                          'day': r['day_type'][:3], 'hour': r['h'], 'n': r['n'], 'ontime': r['ot']})
        sn = sum(int(r['n']) for r in s if r['route_number'] not in EXCLUDED)
        hn = sum(int(r['n']) for r in h if r['route_number'] not in EXCLUDED)
        print('  %s: %d filas parada (%d salidas) | %d filas hora (%d salidas)' % (key, len(s), sn, len(h), hn))
        if sn != hn:
            print('AVISO: los totales por parada y por hora no coinciden en %s' % key)
        total += sn

    # proteccion: no sobrescribir si la API devolvio algo claramente vacio
    if total == 0:
        print('La API no devolvio salidas; no se modifica nada.'); sys.exit(1)

    stops.sort(key=lambda r: (r['route'], r['dest'], r['stop'], r['month']))
    hours.sort(key=lambda r: (r['route'], r['dest'], r['month'], r['day'], int(r['hour'])))
    if o.dry_run:
        print('dry-run: no se escribe.'); return
    for path, rows, cols in ((pd_, stops, ['route', 'dest', 'stop', 'lat', 'lon', 'month', 'n', 'ontime']),
                             (ph_, hours, ['route', 'dest', 'month', 'day', 'hour', 'n', 'ontime'])):
        with open(path, 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=cols, lineterminator='\n'); w.writeheader(); w.writerows(rows)
    now = dt.datetime.utcnow().strftime('%Y-%m-%dT%H:%MZ')
    st = {'through': rng['b'][:10], 'api_window_start': str(wmin), 'recomputed_months': sorted(keys), 'generated_utc': now}
    json.dump(st, open(os.path.join(o.dir, 'status.json'), 'w'), indent=1)
    # historial de corridas (ultimas 120) para el calendario del admin
    lp = os.path.join(o.dir, 'runs.json')
    log = json.load(open(lp)) if os.path.exists(lp) else []
    log.append({'utc': now, 'from': str(wmin), 'to': rng['b'][:10], 'months': sorted(keys), 'departures': total,
                'stop_rows': len(stops), 'hour_rows': len(hours)})
    json.dump(log[-120:], open(lp, 'w'), separators=(',', ':'))
    print('Listo. Datos hasta', rng['b'][:10])


if __name__ == '__main__':
    main()
