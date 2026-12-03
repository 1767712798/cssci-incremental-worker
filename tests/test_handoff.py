"""Regression tests for the deployer's spreadsheet and browser handoff."""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import unittest

from bs4 import BeautifulSoup
from openpyxl import Workbook, load_workbook

from collector.__main__ import reader_for, registry
from collector.catalog import Article, HtmlCatalog, Issue, require_identity
from collector.export import export_workbook
from collector.handoff import CHINA_TIME, JsonCatalog
from collector.network import AccessRestricted, SourceError
from collector.registry import HANDOFF_HEADERS, HANDOFF_SHEET, assess_page


JOURNAL = {'id': 1, 'name': '示例大学学报（哲学社会科学版）', 'home': 'https://example.com/'}


class HandoffTests(unittest.TestCase):
    def test_missing_model_observation_uses_builtin_reader_per_journal(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            external = JsonCatalog(root)
            fallback = object()
            readers = {'external': external, 'html': fallback}
            try:
                factory = lambda **kwargs: external
                self.assertIs(reader_for(JOURNAL, readers, factory), fallback)
                # A present but restricted result must stay on the JSON route.
                data = {'journal_id': 1, 'journal': JOURNAL['name'], 'access_restricted': True,
                        'observed_at': datetime.now(CHINA_TIME).isoformat()}
                (root / '1.json').write_text(json.dumps(data), encoding='utf-8')
                self.assertIs(reader_for(JOURNAL, readers, factory), external)
                with self.assertRaises(AccessRestricted):
                    external.issues(JOURNAL)
            finally:
                external.close()

    def test_naive_beijing_timestamp_and_local_file_handoff(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            provider = JsonCatalog(root)
            try:
                payload = {'journal_id': 1, 'journal': '示例大学学报（社科版）',
                           'observed_at': datetime.now(CHINA_TIME).replace(tzinfo=None).isoformat(),
                           'confirmed': True, 'covers_recent': True,
                           'issues': [dict(year=2026, issue=5, complete=True,
                                           articles=[dict(title='浏览器论文', pdf_file='papers/report.pdf')])]}
                record = root / '1.json'
                record.write_text(json.dumps(payload), encoding='utf-8')
                issue = provider.issues(JOURNAL).issues[0]
                item = provider.articles(JOURNAL, issue).articles[0]
                path = root / 'files/1/papers/report.pdf'
                path.parent.mkdir(parents=True)
                path.write_bytes(b'%PDF-1.4\nexample payload')
                output = root / 'output.part'
                with patch.object(provider.client, 'request', side_effect=AssertionError('本地文件不应请求网站')):
                    self.assertTrue(provider.download(JOURNAL, issue, item, output))
                self.assertEqual(output.read_bytes(), path.read_bytes())
                invalid = Article(item.title, pdf_file='../2/report.pdf')
                with self.assertRaisesRegex(SourceError, '相对 PDF 路径'):
                    provider.download(JOURNAL, issue, invalid, output)
                payload['observed_at'] = '随便一个日期'
                record.write_text(json.dumps(payload), encoding='utf-8')
                with self.assertRaisesRegex(SourceError, 'observed_at'):
                    provider.issues(JOURNAL)
            finally:
                provider.close()

    def test_scan_and_runtime_agree_on_edition_abbreviation(self):
        html = ('<title>示例大学学报（社科版）</title>'
                '<a href="/issues/2026/4">2026年第4期</a>'
                '<a href="/issues/2026/5">2026年第5期</a>')
        _, status, _ = assess_page(JOURNAL['name'], JOURNAL['home'], html, None)
        self.assertEqual(status, '已验证')
        require_identity(JOURNAL['name'], '示例大学学报（社科版）')
        with self.assertRaises(SourceError):
            require_identity(JOURNAL['name'], '示例大学学报（自然科学版）')
        reader = HtmlCatalog()
        try:
            with patch('collector.catalog.get_soup', return_value=(JOURNAL['home'], BeautifulSoup(html, 'html.parser'))):
                self.assertEqual([i.order for i in reader.issues(JOURNAL).issues], [(2026, 4), (2026, 5)])
        finally:
            reader.close()

    def test_four_column_workbook_and_optional_source_columns(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            record = dict(JOURNAL, archive_url='', seed_url='https://example.com/archive',
                          excel_entry='https://example.com/current', mark='', excluded=False,
                          status='候选待核验', seed_verification='已人工核实')
            excluded = dict(record, id=2, name='知网样本', excluded=True, mark='知网')
            data = root / 'catalog.json'
            data.write_text(json.dumps([record, excluded]), encoding='utf-8')
            handoff = root / 'handoff.xlsx'
            export_workbook([record, excluded], handoff)
            book = load_workbook(handoff, read_only=True)
            try:
                self.assertEqual(next(book[HANDOFF_SHEET].values), HANDOFF_HEADERS)
                self.assertFalse(any(str(row[0]).startswith('F 列') for row in book['汇总'].values))
            finally:
                book.close()
            self.assertEqual(registry(data, handoff), [record])
            original = root / 'original.xlsx'
            book = Workbook()
            book.active.title = 'CSSCI'
            book.active.append(('序号', '期刊名称', '官方网站', '是否下载'))
            book.active.append((1, record['name'], record['home'], ''))
            book.active.append((2, excluded['name'], excluded['home'], '知网'))
            book.save(original)
            book.close()
            self.assertEqual(registry(data, original), [record, excluded])


if __name__ == '__main__':
    unittest.main()
