"""Persist incremental progress and write only verified PDFs."""
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import unicodedata

import fitz

from .catalog import Issue, require_identity
from .network import AccessRestricted, SourceError


class PdfNeedsReview(SourceError):
    def __init__(self, reason, digest, pages):
        super().__init__(reason)
        self.digest = digest
        self.pages = pages


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def normalize(text):
    return re.sub(r'[^\w\u4e00-\u9fff]', '', unicodedata.normalize('NFKC', text or '').casefold()).replace('_', '')


def safe_name(text, limit):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', text).strip(' .')[:limit].rstrip(' .')
    return value if value and not re.fullmatch(r'(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?', value, re.I) else '_' + value


def brief(error):
    text = re.sub(r'([?&](?:token|key|signature|session|auth)=)[^&\s]+', r'\1[已省略]', str(error), flags=re.I)
    return ' '.join(text.split())[:320]


def article_key(issue, article):
    if article.doi:
        raw = 'doi:' + re.sub(r'^https?://(?:dx\.)?doi\.org/|^doi:\s*', '', article.doi.strip(), flags=re.I).casefold()
    elif article.source_id:
        raw = 'source:' + article.source_id.strip()
    else:
        raw = f'{issue.year}/{issue.number}/{normalize(article.title)}/{normalize(article.author)}'
    return sha256(raw.encode()).hexdigest()


def verify_pdf(path, title):
    if not path.is_file() or not 16 <= path.stat().st_size <= 100_000_000:
        raise SourceError('PDF 不存在、为空或超过100MB')
    with path.open('rb') as stream:
        if b'%PDF-' not in stream.read(1024):
            raise SourceError('返回内容没有 PDF 文件签名')
        stream.seek(0)
        digest = sha256()
        for chunk in iter(lambda: stream.read(262144), b''):
            digest.update(chunk)
    with fitz.open(path, filetype='pdf') as document:
        if document.needs_pass or document.page_count < 1:
            raise SourceError('PDF 无法读取或没有有效页面')
        pages = document.page_count
        text = '\n'.join(document.load_page(i).get_text() for i in range(min(2, pages)))
        digest_hex = digest.hexdigest()
        content = normalize(text)
        expected = normalize(title)
        if not content:
            raise PdfNeedsReview('PDF 前两页未提取到文字，需要 OCR 或人工核验', digest_hex, pages)
        # A short title must appear as a separate text line. Checking
        # arbitrary substrings would accept unrelated article body text.
        if len(expected) < 4:
            matched = bool(expected) and any(normalize(line) == expected for line in text.splitlines())
        else:
            matched = expected[:18] in content
        if not matched:
            raise PdfNeedsReview('PDF 首页标题未通过目录匹配', digest_hex, pages)
        return digest_hex, pages


class State:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / 'state.sqlite3')
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS journals(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL,
            start_year INTEGER NOT NULL, start_issue INTEGER NOT NULL,
            last_year INTEGER, last_issue INTEGER
          );
          CREATE TABLE IF NOT EXISTS issues(
            id INTEGER NOT NULL, year INTEGER NOT NULL, issue INTEGER NOT NULL,
            url TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL, updated TEXT NOT NULL,
            PRIMARY KEY(id, year, issue)
          );
          CREATE TABLE IF NOT EXISTS articles(
            id INTEGER NOT NULL, key TEXT NOT NULL, year INTEGER NOT NULL, issue INTEGER NOT NULL,
            title TEXT NOT NULL, status TEXT NOT NULL, path TEXT NOT NULL,
            hash TEXT NOT NULL, pages INTEGER NOT NULL, error TEXT NOT NULL, updated TEXT NOT NULL,
            PRIMARY KEY(id, key)
          );
        """)

    def close(self):
        self.db.close()

    def checkpoint(self, journal):
        row = self.db.execute('SELECT * FROM journals WHERE id=?', (journal['id'],)).fetchone()
        if row is None:
            return None, None
        if normalize(row['name']) != normalize(journal['name']):
            raise SourceError('期刊序号与已有进度的刊名不一致')
        last = (row['last_year'], row['last_issue']) if row['last_year'] else None
        return (row['start_year'], row['start_issue']), last

    def start(self, journal, issue):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO journals(id,name,start_year,start_issue) VALUES(?,?,?,?)',
                            (journal['id'], journal['name'], *issue.order))

    def advance(self, journal, issue):
        with self.db:
            self.db.execute('UPDATE journals SET last_year=?,last_issue=? WHERE id=?',
                            (*issue.order, journal['id']))

    def backlogs(self, journal):
        return {(row['year'], row['issue']): row['url'] for row in self.db.execute("""
            SELECT i.year, i.issue, i.url FROM issues i WHERE i.id=? AND (
                i.status IN ('partial', 'error') OR EXISTS (
                    SELECT 1 FROM articles a WHERE a.id=i.id AND a.year=i.year AND a.issue=i.issue
                    AND a.status='awaiting_pdf'
                )
            )
        """, (journal['id'],))}

    def mark_issue(self, journal, issue, status, reason=''):
        with self.db:
            self.db.execute("""
                INSERT INTO issues VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(id, year, issue) DO UPDATE SET
                    url=COALESCE(NULLIF(excluded.url, ''), issues.url),
                    status=excluded.status, reason=excluded.reason, updated=excluded.updated
            """, (journal['id'], *issue.order, issue.url, status, reason, utcnow()))

    def article_result(self, journal, key):
        return self.db.execute('SELECT * FROM articles WHERE id=? AND key=?', (journal['id'], key)).fetchone()

    def save_article(self, journal, issue, article, key, status, path='', digest='', pages=0, error=''):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO articles VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                            (journal['id'], key, *issue.order, article.title, status, str(path), digest, pages, error, utcnow()))


class Worker:
    def __init__(self, state, reader, recent=2):
        self.state, self.reader, self.recent = state, reader, recent

    @contextmanager
    def staged(self):
        folder = self.state.root / 'staging'
        folder.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(suffix='.part', dir=folder, delete=False) as stream:
            path = Path(stream.name)
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)

    def save_pdf(self, journal, issue, article, key):
        previous = self.state.article_result(journal, key)
        if previous and previous['status'] == 'downloaded':
            file = (self.state.root / previous['path']).resolve()
            if file.is_relative_to(self.state.root) and file.is_file():
                return 'reused'
        with self.staged() as part:
            if not self.reader.download(journal, issue, article, part):
                self.state.save_article(journal, issue, article, key, 'awaiting_pdf', error='官网暂未提供公开 PDF')
                return 'awaiting_pdf'
            journal_dir = f'{journal["id"]:03d}_{safe_name(journal["name"], 55)}'
            issue_dir = f'{issue.year}年第{issue.number:02d}期'
            subdir = Path('cssci', journal_dir, str(issue.year), issue_dir)
            prefix = f'{safe_name(article.title, 55)}_{key[:12]}'
            try:
                digest, pages = verify_pdf(part, article.title)
            except PdfNeedsReview as exc:
                relative = Path('review', subdir, f'{prefix}_{exc.digest}.pdf')
                candidate = self.checked_output(relative)
                if not candidate.exists():
                    part.rename(candidate)
                self.state.save_article(journal, issue, article, key, 'review_required', relative,
                                        exc.digest, exc.pages, str(exc))
                return 'review_required'
            relative = Path('pdf', subdir, f'{prefix}.pdf')
            destination = self.checked_output(relative)
            if destination.exists():
                installed, _ = verify_pdf(destination, article.title)
                if installed != digest:
                    raise SourceError('同名文件与新下载内容哈希不一致，保留原件')
            else:
                part.rename(destination)
        self.state.save_article(journal, issue, article, key, 'downloaded', relative, digest, pages)
        return 'downloaded'

    def checked_output(self, relative):
        destination = (self.state.root / relative).resolve()
        if not destination.is_relative_to(self.state.root):
            raise SourceError('归档路径超出数据目录')
        destination.parent.mkdir(parents=True, exist_ok=True)
        return destination

    def collect_issue(self, journal, issue, contents):
        counts = Counter()
        reasons = []
        seen = set()
        for article in contents.articles:
            if not article.title.strip():
                counts['errors'] += 1
                reasons.append('刊期记录缺少文章标题')
                continue
            key = article_key(issue, article)
            if key in seen:
                continue
            seen.add(key)
            try:
                outcome = self.save_pdf(journal, issue, article, key)
                counts[outcome] += 1
                if outcome == 'review_required':
                    reasons.append(self.state.article_result(journal, key)['error'])
            except AccessRestricted as exc:
                self.state.save_article(journal, issue, article, key, 'error', error=brief(exc))
                return counts, brief(exc), True
            except Exception as exc:
                counts['errors'] += 1
                reasons.append(brief(exc))
                self.state.save_article(journal, issue, article, key, 'error', error=brief(exc))
        if not contents.complete:
            reasons.append('本期文章目录有分页或缺口')
        return counts, '；'.join(dict.fromkeys(reasons))[:600], False

    def collect(self, journal, inspect_only=False):
        floor, last = self.state.checkpoint(journal)
        index = self.reader.issues(journal, last)
        require_identity(journal['name'], index.journal)
        issues = sorted(index.issues, key=lambda issue: issue.order)
        orders = [issue.order for issue in issues]
        if not index.confirmed or not index.covers_recent or not orders or len(set(orders)) != len(orders):
            raise SourceError('刊期列表不完整或身份未确认，已保留已有进度')
        if any(not 1900 <= year <= 2099 or not 1 <= number <= 99 for year, number in orders):
            raise SourceError('刊期列表含无效年份或期号')
        if last and last not in orders:
            raise SourceError('目录未覆盖上次刊期，需读取后续页核对新增范围')
        deferred = []
        if floor is None:
            targets = issues[-1:]
        else:
            pending = self.state.backlogs(journal)
            recent = set(orders[-self.recent:])
            targets = [issue for issue in issues if issue.order >= floor and
                       (last is None or issue.order > last or issue.order in recent or issue.order in pending)]
            known = set(orders)
            for point, url in pending.items():
                if point in known or point < floor:
                    continue
                if url and last and point <= last:
                    targets.append(Issue(*point, url=url))
                else:
                    deferred.append({'issue': list(point), 'error': '目录未覆盖待补刊期，已保留补抓记录'})
            targets.sort(key=lambda issue: issue.order)
        report = {'id': journal['id'], 'name': journal['name'], 'latest': list(orders[-1]),
                  'targets': [list(issue.order) for issue in targets], 'counts': {}, 'issues': deferred}
        if inspect_only:
            return dict(report, status='已识别目录')
        totals = Counter()
        advance_possible = True
        for issue in targets:
            advances_checkpoint = last is None or issue.order > last
            try:
                contents = self.reader.articles(journal, issue)
                require_identity(journal['name'], contents.journal)
                if (contents.year, contents.issue) != issue.order or not contents.articles:
                    raise SourceError('文章列表无内容或返回了其他刊期')
            except Exception as exc:
                reason = brief(exc)
                self.state.mark_issue(journal, issue, 'error', reason)
                report['issues'].append({'issue': list(issue.order), 'error': reason})
                if advances_checkpoint:
                    advance_possible = False
                if isinstance(exc, AccessRestricted):
                    break
                continue
            self.state.start(journal, issue)
            counts, reason, blocked = self.collect_issue(journal, issue, contents)
            totals.update(counts)
            self.state.mark_issue(journal, issue, 'partial' if reason else 'checked', reason)
            report['issues'].append({'issue': list(issue.order), 'url': issue.url, 'counts': dict(counts), 'error': reason})
            if not contents.complete and advances_checkpoint:
                advance_possible = False
            if advance_possible and advances_checkpoint:
                self.state.advance(journal, issue)
            if blocked:
                break
        status = '有缺口' if any(row.get('error') for row in report['issues']) else '已检查'
        return dict(report, counts=dict(totals), status=status)


def write_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(report, ensure_ascii=False, indent=2)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(data, encoding='utf-8')
    tmp.replace(path)
