"""Make the road file that Baktun's route finder (app/routes.py) reads: main roads, one-way streets, forbidden turns,
road numbers and exit signs, in one file per area. See docs/MAPS.md, "Directions".

Usage (needs internet, a C++ compiler, and once: pip install pyarrow fsspec aiohttp requests):
  python scripts/build_routes.py OUT --release 2026-12-16.0 --name americas --bbox -170,-56,-30,72

Steps: 1. read the main roads of the area from Overture Maps, 2. write them as plain records, 3. scripts/routes.cpp
joins them into a network and works out the shortcuts that let a small computer find a long route in a moment.

Source: Overture Maps, theme "transportation" (https://docs.overturemaps.org/guides/transportation), made from
OpenStreetMap: (c) OpenStreetMap contributors, ODbL. It may be sold with that credit; the road file itself stays ODbL.
"""
import argparse
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

BUCKET = 'https://overturemaps-us-west-2.s3.amazonaws.com/'
CLASSES = ('motorway', 'trunk', 'primary', 'secondary', 'tertiary')
COLUMNS = ['id', 'names.primary', 'class', 'subclass', 'connectors', 'road_flags', 'access_restrictions', 'speed_limits',
           'prohibited_transitions', 'routes.list.element.ref', 'routes.list.element.network', 'destinations', 'geometry', 'bbox']
CAR = {'vehicle', 'motor_vehicle', 'car'}
EXPRESS = re.compile(r'carril(es)? expreso|express lane|\bHOV\b|\bHOT lane|managed lane|\b(I-?)?\d+ express\b|texpress', re.I)     # toll or carpool lanes beside the ordinary ones, some open only part of the day
CLOSED = {'is_under_construction', 'is_abandoned'}
CREDIT = '(c) OpenStreetMap contributors, Overture Maps Foundation'


def key(text):
    """A connector's or road's long id as a 64-bit number."""
    return int.from_bytes(hashlib.blake2b((text or '').encode(), digest_size=8).digest(), 'little')


def number(network, ref):
    """The road number as people write it: US:I 10 -> I-10, US:PR:primary 52 -> PR-52. Empty: not worth showing."""
    ref, network = (ref or '').strip(), network or ''
    if not ref or re.search(r'auto_trail|historic|scenic|NHS|GRIP', network, re.I):
        return ''
    if re.search(r'[^\W\d]{2}', ref):                       # it has its letters already
        return ref
    parts = network.split(':')
    if parts[0] == 'US' and len(parts) > 1:
        kind = parts[2] if len(parts) > 2 else ''
        after = {'Alternate': ' ALT', 'Business': ' BUS', 'Bypass': ' BYP', 'Truck': ' TRUCK'}.get(kind, '')
        if parts[1] == 'I':
            return f'I-{ref}{after}'
        if parts[1] == 'US':
            return f'US {ref}{after}'
        if kind in ('CR', 'FM', 'RM', 'Loop', 'Spur'):
            return f'{kind} {ref}'
        if len(parts[1]) == 2:
            return f'{parts[1]}-{ref}{after}'
        return ref
    if network in ('MX:MX', 'MX:MEX'):
        return f'MEX-{ref}'
    if network in ('AR:national', 'AR:provincial'):
        return ('RN ' if network == 'AR:national' else 'RP ') + ref
    return ref


def covers(between, start, end):
    """A rule for a part of a road counts for a piece when it covers at least half of it."""
    if not between:
        return True
    return min(end, between[1]) - max(start, between[0]) >= (end - start) / 2


def for_cars(when):
    """The rule speaks of every car, at all times."""
    return not (when.get('vehicle') or when.get('using') or when.get('during') or (when.get('mode') and not CAR & set(when['mode'])))


def ways(rules, flags, start, end):
    """Which way a car may drive this piece: 1 = along the line, 2 = against it, 3 = both, 0 = closed."""
    if any(CLOSED & set(f['values'] or ()) and covers(f['between'], start, end) for f in flags or ()):
        return 0
    open_ = 3
    for rule in rules or ():
        when = rule['when'] or {}
        if not for_cars(when) or not covers(rule['between'], start, end):
            continue
        which = {'forward': 1, 'backward': 2}.get(when.get('heading'), 3)
        private = set(when.get('recognized') or ()) & {'as_private', 'as_permitted', 'as_employee', 'as_student'}
        if rule['access_type'] == 'denied' or private:
            if not (rule['access_type'] == 'denied' and when.get('recognized')):
                open_ &= ~which
        else:
            open_ |= which
    return open_


def limit(rules, start, end):
    """The speed limit in km/h, 0 when the map does not know it."""
    for rule in rules or ():
        top = rule['max_speed']
        when = rule['when'] or {}
        if top and top['value'] and for_cars(when) and not when.get('recognized') and covers(rule['between'], start, end):
            return min(255, round(top['value'] * (1.609344 if top['unit'] == 'mph' else 1)))
    return 0


def text(value, most=90):
    return re.sub(r'\s+', ' ', value or '').strip()[:most].encode('utf-8')


def record(row):
    """One road as bytes for scripts/routes.cpp."""
    connectors = row['connectors'] or []
    if len(connectors) < 2 or row['geometry'][:5] != b'\x01\x02\x00\x00\x00' or \
            EXPRESS.search((row['names'] or {}).get('primary') or ''):
        return b''
    numbers = list(dict.fromkeys(n for n in (number(r['network'], r['ref']) for r in row['routes'] or ()) if n))[:2]
    name, road = text((row['names'] or {}).get('primary')), text(' / '.join(numbers), 40)
    out = [struct.pack('<QBBHHH', key(row['id']), CLASSES.index(row['class']), row['subclass'] == 'link', len(name), len(road), len(connectors)),
           name, road]
    for c in connectors:
        out.append(struct.pack('<Qd', key(c['connector_id']), c['at']))
    for a, b in zip(connectors, connectors[1:]):
        span = a['at'], b['at']
        out.append(struct.pack('<BB', ways(row['access_restrictions'], row['road_flags'], *span), limit(row['speed_limits'], *span)))
    signs = []
    for d in row['destinations'] or ():
        labels = [l['value'] for l in d['labels'] or () if l['value'] and l['type'] != 'street'][:3]
        if labels and d['to_segment_id'] and d['to_connector_id']:
            sign = text(', '.join(dict.fromkeys(labels)))
            signs.append(struct.pack('<QQBH', key(d['to_connector_id']), key(d['to_segment_id']), d['final_heading'] == 'backward', len(sign)) + sign)
    turns = []
    for p in row['prohibited_transitions'] or ():
        when = p['when'] or {}
        if len(p['sequence'] or ()) == 1 and not (when.get('vehicle') or when.get('using') or when.get('recognized') or
                                                  (when.get('mode') and not CAR & set(when['mode']))):
            step = p['sequence'][0]
            turns.append(struct.pack('<QQBB', key(step['connector_id']), key(step['segment_id']),
                                     {'forward': 1, 'backward': 2}.get(when.get('heading'), 3), p['final_heading'] == 'backward'))
    line = row['geometry'][5:]
    out += [struct.pack('<HH', len(signs), len(turns)), *signs, *turns, line]
    return b''.join(out)


def files_of(release):
    """Overture's files with the area of each piece (row group) -> [(file, piece, west, south, east, north)]."""
    import pyarrow.parquet as pq
    listing = f'{BUCKET}?list-type=2&prefix=release/{release}/theme%3Dtransportation/type%3Dsegment/'
    with urllib.request.urlopen(listing, timeout=60) as answer:
        keys = re.findall(r'<Key>([^<]+\.parquet)</Key>', answer.read().decode('utf-8'))
    if not keys:
        raise SystemExit(f'No release {release}; see https://docs.overturemaps.org/release-calendar')
    for name in keys:
        meta = pq.ParquetFile(web().open(BUCKET + name.replace('=', '%3D'))).metadata
        for group in range(meta.num_row_groups):
            piece = meta.row_group(group)
            box = {piece.column(i).path_in_schema: piece.column(i).statistics for i in range(piece.num_columns)}
            yield (name, group, box['bbox.xmin'].min, box['bbox.ymin'].min, box['bbox.xmax'].max, box['bbox.ymax'].max)


def web():
    import fsspec
    return fsspec.filesystem('https', client_kwargs={'trust_env': True})


def fetch(job):
    """Some pieces of one of Overture's files -> records of the main roads in them."""
    name, groups, box, target = job
    if target.is_file():
        return target
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    for attempt in range(6):
        try:
            source = pq.ParquetFile(web().open(BUCKET + name.replace('=', '%3D'), cache_type='none'), pre_buffer=True)
            table = source.read_row_groups(groups, columns=COLUMNS)
            write(table.filter(pc.is_in(table['class'], pa.array(CLASSES))), box, target)
            return target
        except OSError as error:                            # a cut connection: once more
            print(f'  {target.name}: {error}', flush=True)
            time.sleep(5)
    raise SystemExit(f'{name} could not be read')


def write(table, box, target):
    west, south, east, north = box
    partial = target.with_suffix('.part')
    with open(partial, 'wb') as out:
        for batch in table.to_batches(20000):
            for row in batch.to_pylist():
                b = row['bbox']
                if b['xmin'] < east and b['xmax'] > west and b['ymin'] < north and b['ymax'] > south:
                    out.write(record(row))
    os.replace(partial, target)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('out', type=Path, help='folder for the road file')
    parser.add_argument('--release', required=True, help='Overture release, e.g. 2026-12-16.0')
    parser.add_argument('--name', required=True, help='name of the area, e.g. americas: makes americas-routes.bin')
    parser.add_argument('--bbox', required=True, help='west,south,east,north in degrees')
    parser.add_argument('--work', type=Path, help='folder for the pieces (default: OUT/routes-work)')
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[a-z0-9-]+', args.name):
        raise SystemExit('--name: small letters, digits and "-" only')
    box = tuple(float(x) for x in args.bbox.split(','))
    work = args.work or args.out / 'routes-work'
    for folder in (args.out, work):
        folder.mkdir(parents=True, exist_ok=True)
    program = work / 'routes'
    subprocess.run([os.environ.get('CXX', 'c++'), '-O2', '-std=c++17', '-o', str(program), str(Path(__file__).with_name('routes.cpp'))], check=True)
    wanted = {}
    for name, group, w, s, e, n in files_of(args.release):
        if w < box[2] and e > box[0] and s < box[3] and n > box[1]:
            wanted.setdefault(name, []).append(group)
    jobs = [(name, groups[i:i + 8], box, work / f'{args.name}-{args.release}-{name.rsplit("/", 1)[1][:10]}-{groups[i]:03}.roads')
            for name, groups in wanted.items() for i in range(0, len(groups), 8)]
    with ProcessPoolExecutor(args.workers) as pool:
        pieces = sorted(pool.map(fetch, jobs))                # always in the same order: the same roads give the same file
    about = json.dumps({'name': args.name, 'source': f'Overture Maps {args.release}', 'bbox': box, 'credit': CREDIT, 'license': 'ODbL-1.0'})
    target = args.out / f'{args.name}-routes.bin'
    partial = target.with_suffix('.part')
    subprocess.run([str(program), str(partial), about], input='\n'.join(map(str, pieces)), text=True, check=True)
    os.replace(partial, target)
    print(f'{target}: {target.stat().st_size / 1e6:.0f} MB')


if __name__ == '__main__':
    sys.exit(main())
