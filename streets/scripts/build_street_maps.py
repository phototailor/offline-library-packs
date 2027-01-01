"""Cut the street maps of the Americas (v0.36.0), one file for each state, province or country. See docs/MAPS.md, "Street maps".

  python scripts/build_street_maps.py outlines SOURCES                   write scripts/street_areas.geojson again
  python scripts/build_street_maps.py cut OUT --source WORLD [--only puerto-rico us-florida]   cut the files, SHA256SUMS too
  python scripts/build_street_maps.py check OUT places.sqlite            is every town on a street map?
  python scripts/build_street_maps.py packs OUT --url https://.../download/RELEASE      write them into app/packs.json

WORLD is a Protomaps world map, such as https://build.protomaps.com/20270101.pmtiles. "cut" needs the `pmtiles` program
(github.com/protomaps/go-pmtiles); another version packs the same map into other bytes. "outlines" needs `pip install shapely
pyshp` and, in SOURCES: cb_2024_us_state_500k.zip (U.S. Census Bureau) and ne_10m_admin_0_countries.geojson and
ne_10m_admin_1_states_provinces.geojson (Natural Earth); all three are in the public domain.

Each file holds zoom 11 to 14 only: up to zoom 10 the Map of the Americas is there already. A square on a border is
complete in the files of both sides, so the Map page never has to put two halves together."""
import argparse
import bisect
import gzip
import hashlib
import json
import math
import os
import sqlite3
import struct
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
AREAS = SOURCE / 'scripts/street_areas.geojson'
CATALOG = SOURCE / 'app/packs.json'
ZOOMS = (11, 14)
LARGE_DRIVE = 460                  # real GB: from a 512 GB drive on, all of them are ticked
NEAR, SEA, FINE = .03, .3, .01     # degrees: room around the land, room for islands off the coast, how exact the outline is
CANADA = {'alberta': ('Alberta', 'AB'), 'atlantic': ('Atlantic provinces', 'NB NS PE NL'), 'british-columbia': ('British Columbia', 'BC'),
          'manitoba': ('Manitoba', 'MB'), 'northwest-territories': ('Northwest Territories', 'NT'), 'ontario': ('Ontario', 'ON'),
          'quebec': ('Quebec', 'QC'), 'saskatchewan': ('Saskatchewan', 'SK'), 'yukon': ('Yukon', 'YT')}
NORTH_BRAZIL, SOUTH_BRAZIL = 'AC AL AM AP BA CE MA PA PB PE PI RN RO RR SE TO', 'DF ES GO MG MS MT PR RJ RS SC SP'
COUNTRIES = {'greenland': ('Greenland', 'GRL'), 'mexico': ('Mexico', 'MEX'), 'central-america': ('Central America', 'GTM BLZ HND SLV NIC CRI PAN'),
             'caribbean': ('Caribbean', 'CUB USG HTI DOM JAM CYM TCA BHS BMU ABW CUW TTO GRD VCT BRB LCA DMA MSR ATG KNA BLM AIA MAF SXM'),
             'argentina': ('Argentina', 'ARG FLK'), 'bolivia': ('Bolivia', 'BOL'), 'chile': ('Chile', 'CHL SPI'), 'colombia': ('Colombia', 'COL'),
             'ecuador': ('Ecuador', 'ECU'), 'guianas': ('Guyana, Suriname and French Guiana', 'GUY SUR'), 'paraguay': ('Paraguay', 'PRY'),
             'peru': ('Peru', 'PER'), 'uruguay': ('Uruguay', 'URY'), 'venezuela': ('Venezuela', 'VEN')}


def outlines(sources):
    """The outline of each street map: the land, a little more, and the sea around it with its islands."""
    import shapefile
    from shapely import make_valid, set_precision
    from shapely.geometry import MultiPolygon, Polygon, box, mapping, shape
    from shapely.ops import unary_union

    def land(geometry):
        return make_valid(shape(geometry).simplify(.004))
    states = {s.record['STUSPS']: (s.record['NAME'], land(s.shape.__geo_interface__))
              for s in shapefile.Reader(str(sources / 'cb_2024_us_state_500k.zip')).shapeRecords()}
    parts = {f['properties']['iso_3166_2']: land(f['geometry']) for f in json.loads((sources / 'ne_10m_admin_1_states_provinces.geojson').read_text(encoding='utf-8'))['features']
             if f['geometry'] and f['properties']['iso_3166_2'][:3] in ('CA-', 'BR-')}
    world = {f['properties']['ADM0_A3']: land(f['geometry']).intersection(box(-180, -56.5, -10, 84))
             for f in json.loads((sources / 'ne_10m_admin_0_countries.geojson').read_text(encoding='utf-8'))['features']}

    def join(table, codes, before=''):
        return unary_union([table[before + code] for code in codes.split()])
    areas = {'puerto-rico': ('Puerto Rico and the Virgin Islands', unary_union([states['PR'][1], states['VI'][1], world['VGB']]))}
    for code, (name, area) in sorted(states.items(), key=lambda item: item[1][0]):
        key = 'us-' + name.lower().replace(' ', '-')
        if code == 'MD':
            name, area = 'Maryland and Washington, D.C.', area.union(states['DC'][1])
        if code == 'AK':
            area = area.intersection(box(-180, 50, -129, 72))      # not the last islands, beyond 180 degrees
        if code not in ('PR', 'VI', 'GU', 'AS', 'MP', 'DC'):
            areas[key] = (name, area)
    for key, (name, codes) in CANADA.items():
        areas['ca-' + key] = (name, join(parts, codes, 'CA-'))
    areas['ca-atlantic'] = ('Atlantic provinces', areas['ca-atlantic'][1].union(world['SPM']))       # with Saint Pierre and Miquelon
    areas['ca-nunavut-west'] = ('Nunavut: west', parts['CA-NU'].intersection(box(-130, 50, -88, 84)))       # as one file, 2.4 GB
    areas['ca-nunavut-east'] = ('Nunavut: east', parts['CA-NU'].intersection(box(-88, 50, -50, 84)))
    for key, (name, codes) in COUNTRIES.items():
        areas[key] = (name, join(world, codes))
    areas['caribbean'] = ('Caribbean', unary_union([areas['caribbean'][1], world['FRA'].intersection(box(-64, 10, -58, 19)), world['NLD'].intersection(box(-70, 10, -60, 19)),
                                                     box(-78.5, 27.1, -78.1, 27.3)]))        # Grand Cay, which the outlines lack
    areas['guianas'] = (areas['guianas'][0], areas['guianas'][1].union(world['FRA'].intersection(box(-55, 1, -51, 7))))
    areas['brazil-north'] = ('Brazil: north and northeast', join(parts, NORTH_BRAZIL, 'BR-'))
    areas['brazil-south'] = ('Brazil: center and south', join(parts, SOUTH_BRAZIL, 'BR-'))

    def outline(key):
        area = areas[key][1]
        west, south, east, north = area.bounds
        near = box(west - 1, south - 1, east + 1, north + 1)
        others = unary_union([other.intersection(near) for other in [*(a for k, (_, a) in areas.items() if k != key), world['RUS'], world['ISL']]])
        sea = area.simplify(.05).buffer(SEA, quad_segs=2).difference(others.buffer(.001, quad_segs=1))
        whole = unary_union([area.buffer(NEAR, quad_segs=2), sea]).simplify(FINE).intersection(box(-180, -57, -10, 84))
        whole = make_valid(set_precision(whole, .001))
        pieces = [p for p in getattr(whole, 'geoms', [whole]) if p.geom_type == 'Polygon' and p.area > 1e-4]
        return mapping(MultiPolygon([Polygon(p.exterior, [h for h in p.interiors if Polygon(h).area > .002]) for p in pieces]))

    def rounded(value):
        return [rounded(v) for v in value] if isinstance(value, (list, tuple)) else round(value, 3)
    lines = [json.dumps({'type': 'Feature', 'properties': {'file': f'streets-{key}', 'name': name},
                         'geometry': {'type': 'MultiPolygon', 'coordinates': rounded(outline(key)['coordinates'])}}, separators=(',', ':'))
             for key, (name, _) in areas.items()]
    AREAS.write_bytes(('{"type":"FeatureCollection","features":[\n' + ',\n'.join(lines) + '\n]}\n').encode('utf-8'))
    print(f'{len(lines)} areas, {AREAS.stat().st_size / 1e3:.0f} kB')


def read_areas():
    return json.loads(AREAS.read_text(encoding='utf-8'))['features']


def sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def cut(out, world, program, only=()):
    """One file after another, a few at a time. One that is there already stays."""
    out.mkdir(parents=True, exist_ok=True)
    wanted = [f for f in read_areas() if not only or f['properties']['file'][len('streets-'):] in only]

    def one(feature):
        target = out / f'{feature["properties"]["file"]}.pmtiles'
        if not target.is_file():
            with tempfile.TemporaryDirectory() as tmp:
                region = Path(tmp) / 'region.geojson'
                region.write_text(json.dumps(feature['geometry']), encoding='utf-8')
                partial = target.with_suffix('.part')
                partial.unlink(missing_ok=True)
                subprocess.run([program, 'extract', world, str(partial), f'--region={region}', f'--minzoom={ZOOMS[0]}', f'--maxzoom={ZOOMS[1]}', '--quiet'], check=True)
                os.replace(partial, target)
        print(f'{target.name}: {target.stat().st_size / 1e6:.0f} MB', flush=True)
        return f'{sha256(target)}  {target.name}\n'
    with ThreadPoolExecutor(4) as pool:
        (out / 'SHA256SUMS').write_text(''.join(pool.map(one, wanted)), encoding='utf-8', newline='\n')


# ---- reading a map file (github.com/protomaps/PMTiles, version 3)
def numbers(data):
    value = shift = 0
    for byte in data:
        value |= (byte & 127) << shift
        shift += 7
        if byte < 128:
            yield value
            value = shift = 0


def squares(path):
    """[(first number, how many)] of the squares in a file, in order."""
    with open(path, 'rb') as handle:
        head = handle.read(127)
        root, root_size, _, _, leaves = struct.unpack_from('<5Q', head, 8)

        def directory(at, size):
            handle.seek(at)
            values = numbers(gzip.decompress(handle.read(size)))
            count, tile, found = next(values), 0, []
            for _ in range(count):
                tile += next(values)
                found.append(tile)
            runs, sizes = [next(values) for _ in found], [next(values) for _ in found]
            offset, before = 0, 0
            for tile, run, size in zip(found, runs, sizes):
                value = next(values)
                offset = offset + before if value == 0 else value - 1
                before = size
                if run:
                    yield tile, run
                else:
                    yield from directory(leaves + offset, size)
        return list(directory(root, root_size))


def square_number(zoom, lat, lon):
    """The number of the square that holds a place (squares are numbered along a Hilbert curve)."""
    side = 1 << zoom
    x = min(side - 1, int((lon + 180) / 360 * side))
    y = min(side - 1, int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * side))
    number, step = (4 ** zoom - 1) // 3, side // 2
    while step:
        right, down = int(x & step > 0), int(y & step > 0)
        number += step * step * ((3 * right) ^ down)
        if not down:
            if right:
                x, y = step - 1 - x, step - 1 - y
            x, y = y, x
        x, y = x & (step - 1), y & (step - 1)
        step //= 2
    return number


def check(out, places):
    """The towns of the place search that no street map shows."""
    runs = sorted(run for path in out.glob('streets-*.pmtiles') for run in squares(path))
    begins, ends, last = [], [], 0
    for begin, count in runs:
        last = max(last, begin + count)
        begins.append(begin)
        ends.append(last)
    db = sqlite3.connect(places)
    towns = db.execute('SELECT name, region, country, lat, lon, population FROM places ORDER BY population DESC').fetchall()
    db.close()
    missing = []
    for town in towns:
        number = square_number(ZOOMS[1], town[3], town[4])
        at = bisect.bisect_right(begins, number) - 1
        if at < 0 or ends[at] <= number:
            missing.append(town)
    print(f'{len(towns)} towns, {len(missing)} on no street map')
    for town in missing[:40]:
        print('  ', *town)
    return missing


def packs(out, url):
    """The files as packs in app/packs.json, in the place of the street maps that are there."""
    sums = dict(reversed(line.split()) for line in (out / 'SHA256SUMS').read_text(encoding='utf-8').splitlines())
    catalog = json.loads(CATALOG.read_text(encoding='utf-8'))
    made = []
    for feature in read_areas():
        file, name = f'{feature["properties"]["file"]}.pmtiles', feature['properties']['name']
        size = (out / file).stat().st_size
        if size >= 2 << 30:
            raise SystemExit(f'{file} is larger than GitHub takes (2 GiB)')
        made.append({'id': 'maps-' + file[:-len('.pmtiles')], 'kind': 'maps', 'group': 'streets', 'requires': 'maps-americas',
                     'name': f'Streets: {name}', 'license': 'OpenStreetMap (ODbL)', 'size': size,
                     'files': [{'url': f'{url}/{file}', 'sha256': sums[file], 'size': size, 'save_as': file}], 'source': 'https://www.openstreetmap.org/'})
    others = [p for p in catalog['packs'] if p.get('group') != 'streets']
    at = 1 + next(i for i, p in enumerate(others) if p['id'] == 'maps-americas-routes')
    catalog['packs'] = others[:at] + made + others[at:]
    wanted = [item for item in catalog['recommended'] if not (isinstance(item, dict) and item.get('id', '').startswith('maps-streets-'))]
    at = 1 + wanted.index('maps-asia')
    catalog['recommended'] = wanted[:at] + [{'id': p['id'], 'from': LARGE_DRIVE} for p in made] + wanted[at:]
    CATALOG.write_bytes((json.dumps(catalog, indent=1, ensure_ascii=False) + '\n').encode('utf-8'))
    print(f'{len(made)} packs, {sum(p["size"] for p in made) / 1e9:.1f} GB')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('what', choices=('outlines', 'cut', 'check', 'packs'))
    parser.add_argument('folder', type=Path)
    parser.add_argument('places', type=Path, nargs='?')
    parser.add_argument('--source', help='the world map to cut from')
    parser.add_argument('--pmtiles', default='pmtiles', help='path of the pmtiles program')
    parser.add_argument('--only', nargs='*', default=(), help='only these areas, such as puerto-rico us-florida')
    parser.add_argument('--url', help='the web folder the files will be downloaded from')
    args = parser.parse_args(argv)
    if args.what == 'outlines':
        outlines(args.folder)
    elif args.what == 'cut':
        if not args.source:
            parser.error('cut needs --source')
        cut(args.folder, args.source, args.pmtiles, args.only)
    elif args.what == 'check':
        if not args.places:
            parser.error('check needs places.sqlite')
        check(args.folder, args.places)
    else:
        if not args.url:
            parser.error('packs needs --url')
        packs(args.folder, args.url.rstrip('/'))


if __name__ == '__main__':
    main()
