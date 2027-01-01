"""Packs one road file, always into the same bytes: python3 zip_roads.py FILE.bin OUT.zip"""
import shutil
import sys
import zipfile
from pathlib import Path

source, target = map(Path, sys.argv[1:])
with zipfile.ZipFile(target, 'w') as bundle:
    entry = zipfile.ZipInfo(source.name, (2027, 1, 1, 0, 0, 0))
    entry.compress_type, entry.external_attr, entry.create_system = zipfile.ZIP_DEFLATED, 0o644 << 16, 3
    with open(source, 'rb') as data, bundle.open(entry, 'w') as packed:
        shutil.copyfileobj(data, packed, 1 << 20)
