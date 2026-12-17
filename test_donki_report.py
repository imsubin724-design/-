import csv
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cloud_daily as daily
from publish_daily import prepare_monthly_updates


class DonkiReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = dict(next(source for source in daily.SOURCES if source['name'] == 'Donki'))
        for month in ('2026-08', '2026-10', '2026-11'):
            rows = [dict(rank=str(rank), product=f'Lens {rank}', href=f'donki://test-{rank}',
                         image_url='', eye_image_url='', month=month) for rank in range(1, 29)]
            buffer = io.StringIO()
            writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
            writer.writeheader(); writer.writerows(rows)
            (self.root / f'donki_{month}.csv').write_text(buffer.getvalue(), encoding='utf-8-sig')
        (self.root / 'donki_offline_manual_tags.csv').write_text(
            'href,color,mood,edge\ndonki://test-1,브라운,글로우/하이라이트,슬림링\n', encoding='utf-8-sig')
        (self.root / 'donki_assets').mkdir()
        (self.root / 'donki_assets/eye.png').write_bytes(b'original-image-bytes')
        (self.root / 'donki_product_details.json').write_text(json.dumps({
            'donki://test-1': dict(eye_image_url='donki_assets/eye.png', image_url='https://example.com/model.png',
                                  product_url='https://example.com/product')}), encoding='utf-8')

    def tearDown(self):
        self.temp.cleanup()

    def test_latest_month_and_reviewed_classifications_are_used(self):
        with patch.object(daily, 'ROOT', self.root), patch.object(daily, 'SOURCES', (self.source,)):
            report, _ = daily.build_report()
            self.assertIn('2026-11 월간 자료', report)
            self.assertNotIn('2026-08 월간 자료', report)
            self.assertIn('컬러: <b>브라운</b>', report)
            self.assertIn('data:image/png;base64,', report)
            self.assertIn('TOP 28에서는', report)

    def test_local_cropped_eye_is_embedded_in_email(self):
        with patch.object(daily, 'ROOT', self.root), patch.object(daily, 'SOURCES', (self.source,)), \
                patch.object(daily, 'report_image_bytes', wraps=daily.report_image_bytes) as read, \
                patch.object(daily, 'urlopen') as remote:
            remote.return_value.__enter__.return_value.read.return_value = b'remote-image'
            remote.return_value.__enter__.return_value.headers.get_content_type.return_value = 'image/png'
            report, images = daily.build_report(cid_images=True)
            self.assertIn('cid:donki-1-eye_image_url', report)
            self.assertIn(('donki-1-eye_image_url', b'original-image-bytes', 'image/png'), images)
            self.assertNotIn('src="donki_assets/', report)

    def test_monthly_share_includes_tags_registry_and_binary_assets_and_is_idempotent(self):
        with patch.object(daily, 'ROOT', self.root):
            updates = prepare_monthly_updates(lambda name: None)
            self.assertIn('donki_2026-11.csv', updates)
            self.assertIn('donki_offline_manual_tags.csv', updates)
            self.assertIn('donki_product_details.json', updates)
            self.assertEqual(updates['donki_assets/eye.png'], b'original-image-bytes')
            remote = lambda name: updates.get(name, '').lstrip('\ufeff') if isinstance(updates.get(name), str) else updates.get(name)
            self.assertEqual(prepare_monthly_updates(remote), {})


if __name__ == '__main__':
    unittest.main()
