"""Read published monthly TOP 28 tables from the original Donki PowerPoint."""
import argparse
import csv
import hashlib
import io
import json
import posixpath
import re
import unicodedata
from pathlib import Path
from zipfile import ZipFile
import xml.etree.ElementTree as ET

import requests
from data_store import atomic_text, file_lock, today_kst

ROOT = Path(__file__).resolve().parent
SOURCE = 'https://docs.google.com/presentation/d/1xg_Axh5Qi4UpmOfT9iMEIo-33g1zW_rb/export/pptx'
NS = {'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
      'p': 'http://schemas.openxmlformats.org/presentationml/2006/main'}
FIELDS = ['rank', 'product', 'href', 'image_url', 'eye_image_url', 'product_url', 'dia', 'gdia', 'month']

def name_key(name):
    name = unicodedata.normalize('NFKC', name)
    name = re.sub(r'[（(].*?[)）]', '', name)
    # Japanese color names are stable despite English brand spelling mistakes.
    return ''.join(re.findall(r'[\u3040-\u30ff\u3400-\u9fff0-9]', name)).replace('1', '')

def read_rows(path):
    with path.open(encoding='utf-8-sig', newline='') as handle:
        return list(csv.DictReader(handle))

def parse_months(data):
    result = {}
    with ZipFile(io.BytesIO(data)) as archive:
        names = sorted((n for n in archive.namelist() if re.fullmatch(r'ppt/slides/slide\d+\.xml', n)),
                       key=lambda n: int(re.search(r'slide(\d+)', n).group(1)))
        for name in names:
            root = ET.fromstring(archive.read(name))
            text = ''.join(t.text or '' for t in root.findall('.//a:t', NS))
            date = re.search(r'(20\d{2})年\s*(\d{1,2})月売上', text)
            if not date:
                continue
            month = f'{date[1]}-{int(date[2]):02d}'
            if month in result:
                continue
            table = root.find('.//a:tbl', NS)
            if table is None:
                continue
            rows = []
            table_rows = table.findall('a:tr', NS)
            for index in range(0, len(table_rows) - 1, 2):
                products = table_rows[index].findall('a:tc', NS)
                specs = table_rows[index + 1].findall('a:tc', NS)
                for cell, spec in zip(products, specs):
                    product = ''.join(t.text or '' for t in cell.findall('.//a:t', NS)).strip()
                    match = re.match(r'^(\d+)位\s*(.*)', product)
                    if not match:
                        continue
                    dimensions = unicodedata.normalize('NFKC', ''.join(t.text or '' for t in spec.findall('.//a:t', NS)))
                    values = re.findall(r'\d+\.\d+', dimensions)
                    rows.append(dict(rank=match[1], product=match[2].strip(), month=month,
                                     dia=values[0] + ' mm' if values else '',
                                     gdia=values[1] + ' mm' if len(values) > 1 else ''))
            if sorted(int(r['rank']) for r in rows) != list(range(1, 29)):
                raise ValueError(f'{month}: TOP 28 table incomplete; old records retained')
            rel_name = posixpath.join(posixpath.dirname(name), '_rels', posixpath.basename(name) + '.rels')
            rels = {r.attrib['Id']: posixpath.normpath(posixpath.join(posixpath.dirname(name), r.attrib['Target']))
                    for r in ET.fromstring(archive.read(rel_name))}
            pics = []
            for pic in root.findall('.//p:pic', NS):
                off = pic.find('.//a:off', NS)
                blip = pic.find('.//a:blip', NS)
                if off is not None and blip is not None:
                    rid = blip.attrib.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed')
                    if rid in rels:
                        pics.append((int(off.attrib['y']), int(off.attrib['x']), rels[rid]))
            # Four rows of seven product lens images, matching table order.
            pics.sort()
            ordered = []
            if len(pics) == 28:
                for i in range(0, 28, 7):
                    ordered.extend(sorted(pics[i:i + 7], key=lambda p: p[1]))
            for row, pic in zip(rows, ordered):
                payload = archive.read(pic[2])
                asset = ROOT / 'donki_assets' / (hashlib.sha256(payload).hexdigest()[:20] + Path(pic[2]).suffix)
                asset.parent.mkdir(exist_ok=True)
                if not asset.exists():
                    asset.write_bytes(payload)
                row['source_image'] = asset.relative_to(ROOT).as_posix()
            result[month] = rows
    if not result:
        raise ValueError('No monthly Donki tables found')
    return result

def sync_monthly(local_file=None, force=False):
    with file_lock(ROOT / '.donki.lock'):
        status_path = ROOT / 'donki_update_status.json'
        status = json.loads(status_path.read_text(encoding='utf-8')) if status_path.exists() else {}
        if not local_file and not force and status.get('checked_on') == today_kst():
            return status
        if local_file:
            data = Path(local_file).read_bytes()
        else:
            response = requests.get(SOURCE, timeout=90)
            response.raise_for_status()
            data = response.content
        months = parse_months(data)
        details_path = ROOT / 'donki_product_details.json'
        details = json.loads(details_path.read_text(encoding='utf-8')) if details_path.exists() else {}
        catalog = {}
        for file in sorted(ROOT.glob('donki_????-??.csv')):
            for row in read_rows(file):
                catalog.setdefault(name_key(row['product']), row)
        changed = []
        for month, rows in months.items():
            path = ROOT / f'donki_{month}.csv'
            if path.exists():
                continue  # Keep previously reviewed months untouched.
            output = []
            for row in rows:
                old = catalog.get(name_key(row['product']), {})
                merged = {field: old.get(field, '') for field in FIELDS}
                merged.update({key: value for key, value in row.items() if key in FIELDS})
                merged['href'] = old.get('href') or 'donki://source-' + hashlib.sha256(name_key(row['product']).encode()).hexdigest()[:16]
                merged['image_url'] = old.get('image_url') or row.get('source_image', '')
                for field in ('image_url', 'eye_image_url', 'product_url'):
                    if details.get(merged['href'], {}).get(field):
                        merged[field] = details[merged['href']][field]
                output.append(merged)
                catalog.setdefault(name_key(row['product']), merged)
            if len({r['href'] for r in output}) != 28:
                raise ValueError(f'{month}: ambiguous product identities')
            buffer = io.StringIO(newline='')
            writer = csv.DictWriter(buffer, fieldnames=FIELDS)
            writer.writeheader(); writer.writerows(output)
            atomic_text(path, buffer.getvalue(), encoding='utf-8-sig')
            changed.append(month)
        status = {'checked_on': today_kst(), 'latest_month': max(months), 'added_months': changed, 'source': SOURCE}
        atomic_text(status_path, json.dumps(status, ensure_ascii=False, indent=2))
        return status

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--file')
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args()
    print(json.dumps(sync_monthly(args.file, args.force), ensure_ascii=False))
