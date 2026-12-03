"""Ordinary browser reader for the 安徽大学学报 public archive."""
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as BrowserTimeout, sync_playwright

from .catalog import Article, Issue, IssueContents, IssueIndex, allowed_hosts, require_identity
from .network import AccessRestricted, SourceError, check_public_url, host
from .registry import GUARD


class AhuCatalog:
    def __init__(self, channel=None):
        self.playwright = sync_playwright().start()
        try:
            options = {'channel': channel} if channel else {}
            self.browser = self.playwright.chromium.launch(headless=True, **options)
            self.context = self.browser.new_context(accept_downloads=True)
            self.page = self.context.new_page()
        except Exception:
            self.playwright.stop()
            raise
        self.last_action = 0.0
        self.loaded_issue = None
        self.page.set_default_timeout(10000)
        self.permitted = set()
        self.checked = set()
        self.context.route('**/*', self.route)

    def route(self, route):
        url = route.request.url
        if urlsplit(url).scheme in ('data', 'blob'):
            return route.continue_()
        origin = host(url)
        if origin not in self.permitted:
            return route.abort()
        if origin not in self.checked:
            try:
                check_public_url(url)
            except (SourceError, OSError):
                return route.abort()
            self.checked.add(origin)
        return route.continue_()

    def close(self):
        try:
            self.browser.close()
        finally:
            self.playwright.stop()

    def wait_between_actions(self):
        time.sleep(max(0, self.last_action + 4 - time.monotonic()))
        self.last_action = time.monotonic()

    def failure(self, fallback):
        message = self.page.locator('body').inner_text(timeout=3000)
        if GUARD.search(message) or re.search(r'请先登录|请登录后|访问受限|HTTP 412', message, re.I):
            raise AccessRestricted('页面出现验证或登录要求')
        raise SourceError(fallback)

    def archive(self, journal):
        url = journal['archive_url']
        check_public_url(url)
        self.permitted = allowed_hosts(journal)
        self.wait_between_actions()
        response = self.page.goto(url, wait_until='domcontentloaded', timeout=24000)
        rows = self.page.locator('.Issueline').filter(has=self.page.locator('.issue_directory a'))
        try:
            rows.first.wait_for(state='visible')
        except BrowserTimeout:
            if response and response.status in (401, 403, 412, 429):
                raise AccessRestricted(f'浏览器未能打开公开过刊页，HTTP {response.status}') from None
            self.failure('未看到官网年份与刊期控件')
        self.loaded_issue = None
        return rows

    def issues(self, journal, after=None):
        rows = self.archive(journal)
        require_identity(journal['name'], self.page.locator('body').inner_text())
        issues = {}
        for row in rows.all():
            match = re.search(r'\b((?:19|20)\d{2})\b', row.locator('.year_issue').inner_text())
            if not match:
                continue
            for label in row.locator('.issue_directory a').all_inner_texts():
                label = label.strip()
                if re.fullmatch(r'\d{1,2}', label) and int(label) > 0:
                    point = (int(match[1]), int(label))
                    issues[point] = Issue(*point, label=label, locator=label)
        return IssueIndex(journal['name'], list(issues.values()), bool(issues), after is None or after in issues)

    def open_issue(self, journal, issue):
        if self.loaded_issue == issue.order and host(self.page.url) == host(journal['archive_url']):
            return
        if self.page.url == journal['archive_url']:
            rows = self.page.locator('.Issueline').filter(has=self.page.locator('.issue_directory a'))
        else:
            rows = self.archive(journal)
        item = rows.filter(has=self.page.get_by_text(str(issue.year), exact=True))
        link = item.locator('.issue_directory a').filter(has_text=re.compile(r'^\s*' + re.escape(issue.label) + r'\s*$'))
        if link.count() != 1:
            raise SourceError('刊期按钮不唯一或已发生变化')
        self.wait_between_actions()
        link.click()
        actual = re.compile(rf'{issue.year}\s*年\s*第\s*0?{issue.number}\s*期')
        try:
            self.page.get_by_text(actual).first.wait_for(state='visible')
            self.page.locator('.tab_con2561 .ml_title').first.wait_for(state='visible')
        except BrowserTimeout:
            self.failure('打开刊期后未看到对应的文章目录')
        require_identity(journal['name'], self.page.locator('body').inner_text())
        issue.url = self.page.url
        self.loaded_issue = issue.order

    def articles(self, journal, issue):
        self.open_issue(journal, issue)
        records = []
        for row in self.page.locator('.tab_con2561').all():
            title_link = row.locator('.ml_title a').first
            if not title_link.count():
                continue
            title = title_link.inner_text().strip()
            if not title or re.search(r'^(?:本期目录|封面|封底|目录|征稿启事)$', title):
                continue
            author = row.locator('.ml_author')
            author_text = author.first.inner_text().strip() if author.count() else ''
            records.append(Article(title, author=author_text, locator=title))
        if not records:
            raise SourceError('单期页面没有确认到文章')
        next_buttons = self.page.get_by_role('button', name=re.compile(r'下一页|next page', re.I))
        complete = not any(button.is_visible() and button.is_enabled() for button in next_buttons.all())
        return IssueContents(journal['name'], *issue.order, records, complete)

    def download(self, journal, issue, article, destination: Path):
        self.open_issue(journal, issue)
        rows = self.page.locator('.tab_con2561').filter(has=self.page.get_by_text(article.title, exact=True))
        if rows.count() != 1:
            raise SourceError('文章下载位置不唯一')
        button = rows.get_by_text('<PDF下载>', exact=True)
        if not button.count():
            return False
        self.wait_between_actions()
        try:
            with self.page.expect_download(timeout=22000) as event:
                button.first.click()
            download = event.value
            download.save_as(destination)
            if download.failure():
                raise SourceError('浏览器报告 PDF 下载失败')
        except BrowserTimeout:
            self.failure('浏览器没有收到 PDF 下载文件')
        return True
