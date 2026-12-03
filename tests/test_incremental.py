"""End-to-end checks against an evolving synthetic source and a real SQLite directory."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import fitz

from collector.catalog import Article, Issue, IssueContents, IssueIndex
from collector.network import SourceError
from collector.worker import State, Worker, article_key


JOURNAL = {'id': 1, 'name': 'Example CSSCI Journal'}


class Source:
    def __init__(self):
        self.toc = {}
        self.available = set()
        self.confirmed = True
        self.complete = True
        self.visible = None

    def issues(self, journal, after):
        points = self.toc if self.visible is None else self.visible
        options = [Issue(*key, url=f'https://example.com/{key[0]}/{key[1]}') for key in points]
        return IssueIndex(journal['name'], options, self.confirmed, after is None or after in points)

    def articles(self, journal, issue):
        return IssueContents(journal['name'], *issue.order, self.toc[issue.order], self.complete)

    def download(self, journal, issue, article, destination):
        if article.title not in self.available:
            return False
        with fitz.open() as doc:
            doc.new_page().insert_text((70, 80), article.title)
            doc.save(destination)
        return True


class IncrementalTest(unittest.TestCase):
    def test_baseline_dedup_backfill_and_multiple_new_issues(self):
        with TemporaryDirectory() as folder:
            source = Source()
            source.toc[(2026, 3)] = [Article('Earlier paper stays outside the collection')]
            source.toc[(2026, 4)] = [Article('The initial issue paper'), Article('The paper released later')]
            source.available.add('The initial issue paper')
            state = State(folder)
            worker = Worker(state, source)
            first = worker.collect(JOURNAL)
            self.assertEqual(first['targets'], [[2026, 4]])
            self.assertEqual(first['counts'], {'downloaded': 1, 'awaiting_pdf': 1})
            state.close()

            state = State(folder)
            worker = Worker(state, source)
            repeated = worker.collect(JOURNAL)
            self.assertEqual(repeated['counts'], {'reused': 1, 'awaiting_pdf': 1})
            source.available.add('The paper released later')
            late = worker.collect(JOURNAL)
            self.assertEqual(late['counts'], {'reused': 1, 'downloaded': 1})
            for year, issue, title in ((2026, 5, 'First issue during the break'),
                                       (2026, 6, 'Second issue during the break'),
                                       (2027, 1, 'First issue in the following year')):
                source.toc[year, issue] = [Article(title)]
                source.available.add(title)
            returning = worker.collect(JOURNAL)
            self.assertEqual(returning['targets'], [[2026, 5], [2026, 6], [2027, 1]])
            self.assertEqual(returning['counts'], {'downloaded': 3})
            self.assertEqual(state.checkpoint(JOURNAL), ((2026, 4), (2027, 1)))
            self.assertEqual(len(list(Path(folder).rglob('*.pdf'))), 5)
            self.assertEqual(len(list((Path(folder) / 'pdf' / 'cssci').rglob('*.pdf'))), 5)
            del source.toc[2027, 1]
            with self.assertRaises(SourceError):
                worker.collect(JOURNAL)
            state.close()

    def test_partial_toc_does_not_advance_past_an_unresolved_issue(self):
        with TemporaryDirectory() as folder:
            source = Source()
            source.toc[(2026, 4)] = [Article('The first listed title')]
            state = State(folder)
            worker = Worker(state, source)
            source.complete = False
            result = worker.collect(JOURNAL)
            self.assertEqual(result['status'], '有缺口')
            self.assertEqual(state.checkpoint(JOURNAL), ((2026, 4), None))
            source.complete = True
            source.available.add('The first listed title')
            result = worker.collect(JOURNAL)
            self.assertEqual(result['counts'], {'downloaded': 1})
            self.assertEqual(state.checkpoint(JOURNAL), ((2026, 4), (2026, 4)))
            state.close()

    def test_awaiting_pdf_is_retried_when_previous_issue_leaves_archive_page(self):
        with TemporaryDirectory() as folder:
            state = State(folder)
            try:
                source = Source()
                waiting = 'An earlier article waiting for full text'
                source.toc[(2026, 1)] = [Article(waiting)]
                worker = Worker(state, source)
                self.assertEqual(worker.collect(JOURNAL)['counts'], {'awaiting_pdf': 1})
                for number in range(2, 5):
                    title = f'Article in issue number {number}'
                    source.toc[(2026, number)] = [Article(title)]
                    source.available.add(title)
                worker.collect(JOURNAL)
                self.assertEqual(state.checkpoint(JOURNAL)[1], (2026, 4))
                source.visible = {(2026, 3), (2026, 4)}
                source.available.add(waiting)
                result = worker.collect(JOURNAL)
                self.assertEqual(result['targets'], [[2026, 1], [2026, 3], [2026, 4]])
                self.assertEqual(result['counts'], {'downloaded': 1, 'reused': 2})
                self.assertEqual(state.backlogs(JOURNAL), {})
            finally:
                state.close()

    def test_short_title_is_saved_and_scan_is_preserved_for_review(self):
        class WithScan(Source):
            def download(self, journal, issue, article, destination):
                with fitz.open() as doc:
                    page = doc.new_page()
                    if article.title == '导言':
                        page.insert_text((70, 80), '导言', fontname='china-s')
                    doc.save(destination)
                return True

        with TemporaryDirectory() as folder:
            state = State(folder)
            try:
                issue = Issue(2026, 1)
                short, scan = Article('导言'), Article('A scanned journal article')
                source = WithScan()
                source.toc[issue.order] = [short, scan]
                result = Worker(state, source).collect(JOURNAL)
                self.assertEqual(result['counts'], {'downloaded': 1, 'review_required': 1})
                self.assertEqual(result['status'], '有缺口')
                saved = state.article_result(JOURNAL, article_key(issue, scan))
                self.assertIn('OCR', saved['error'])
                self.assertTrue((Path(folder) / saved['path']).is_file())
                self.assertEqual(len(list((Path(folder) / 'pdf').rglob('*.pdf'))), 1)
            finally:
                state.close()

    def test_saved_path_from_previous_version_is_reused(self):
        with TemporaryDirectory() as folder:
            state = State(folder)
            try:
                source = Source()
                article = Article('A previously archived article')
                issue = Issue(2026, 1)
                source.toc[issue.order] = [article]
                old_path = Path('pdf/cssici/legacy/article.pdf')
                file = Path(folder) / old_path
                file.parent.mkdir(parents=True)
                with fitz.open() as doc:
                    doc.new_page().insert_text((70, 80), article.title)
                    doc.save(file)
                state.save_article(JOURNAL, issue, article, article_key(issue, article), 'downloaded', old_path)
                self.assertEqual(Worker(state, source).collect(JOURNAL)['counts'], {'reused': 1})
                self.assertTrue(file.is_file())
                self.assertFalse((Path(folder) / 'pdf/cssci').exists())
            finally:
                state.close()


if __name__ == '__main__':
    unittest.main()
