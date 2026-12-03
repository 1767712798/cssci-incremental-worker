"""Catalog contract shared by the built-in and independently supplied readers."""
from dataclasses import dataclass, field
from pathlib import Path
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from .network import AccessRestricted, PublicHTTP, SourceError, clean_url, host
from .registry import GUARD, ISSUE_ROUTE, YEAR, archive_links, identity_matches


@dataclass
class Issue:
    year: int
    number: int
    url: str = ''
    label: str = ''
    locator: str = ''
    volume: str = ''

    @property
    def order(self):
        return self.year, self.number


@dataclass
class IssueIndex:
    journal: str
    issues: list[Issue]
    confirmed: bool
    covers_recent: bool


@dataclass
class Article:
    title: str
    source: str = ''
    pdf_url: str = ''
    doi: str = ''
    source_id: str = ''
    author: str = ''
    locator: str = ''
    pdf_file: str = ''


@dataclass
class IssueContents:
    journal: str
    year: int
    issue: int
    articles: list[Article] = field(default_factory=list)
    complete: bool = True


def allowed_hosts(journal):
    return {host(url) for key in ('archive_url', 'seed_url', 'home', 'excel_entry')
            if (url := clean_url(journal.get(key)))} | set(journal.get('file_hosts', []))


def require_identity(name, text):
    if not identity_matches(name, text):
        raise SourceError('页面刊名无法核对')


def get_soup(client, url, journal):
    final, data, charset = client.page(url, allowed_hosts(journal))
    soup = BeautifulSoup(data, 'html.parser', from_encoding=charset)
    if GUARD.search(str(soup)):
        raise AccessRestricted('页面要求验证码或安全验证')
    return final, soup


def issue_coords(url, label):
    p = urlsplit(url)
    args = parse_qs(p.query)
    for year_key, issue_key in (('year_id', 'quarter_id'), ('year', 'issue'), ('Year', 'Issue'), ('yt', 'st')):
        year, issue = args.get(year_key, [''])[0], args.get(issue_key, [''])[0]
        if year.isdigit() and issue.isdigit():
            return int(year), int(issue)
    for pattern in (r'/Y(\d{4})/V[^/]+/I(\d+)(?:/|$)', r'/article/(\d{4})/(\d+)(?:/|$)',
                    r'/article/issue/(\d{4})_\d+_(\d+)(?:/|$)', r'/gkll/a(\d{4})/d(\d+)q\.htm'):
        if match := re.search(pattern, p.path, re.I):
            return int(match[1]), int(match[2])
    match = re.search(r'((?:19|20)\d{2})\s*(?:年|[,，])(?:.{0,15}?卷\s*[,，]?)?\s*第?\s*(\d{1,2})\s*期', label)
    if match:
        return int(match[1]), int(match[2])
    abbreviated = re.search(r'\bNo\.?\s*(\d{1,2})\b', label, re.I)
    years = set(YEAR.findall(label))
    if abbreviated and len(years) == 1 and len(re.findall(r'\bNo\.?\s*\d+', label, re.I)) == 1:
        return int(next(iter(years))), int(abbreviated[1])
    return None


def visible_issue_links(soup, base, journal):
    result = {}
    scopes = soup.select('main, #main, #content, #AbstractList, .archive-list, .issue-list')
    scope = scopes[0] if len(scopes) == 1 else soup
    for anchor in scope.select('a[href]'):
        if anchor['href'].strip() in ('', '#') or anchor['href'].strip().lower().startswith('javascript:'):
            continue
        url = clean_url(urljoin(base, anchor['href']))
        if not url or host(url) not in allowed_hosts(journal):
            continue
        label = anchor.get_text(' ', strip=True)
        point = issue_coords(url, label)
        if not point and ISSUE_ROUTE.search(url):
            for local in list(anchor.parents)[:3]:
                point = issue_coords(url, local.get_text(' ', strip=True))
                if point:
                    break
        if not point or not 1900 <= point[0] <= 2099 or not 1 <= point[1] <= 99:
            continue
        # An article under a MAGTECH issue has an extra page-number segment.
        if re.search(r'/Y\d{4}/V[^/]+/I\d+/\d+', urlsplit(url).path, re.I):
            continue
        current = result.get(point)
        if current and current.url != url:
            continue
        result[point] = Issue(*point, url=url, label=label)
    return list(result.values())


def is_pdf_link(url):
    return bool(re.search(r'\.pdf(?:$|[?#])|create_pdf\.aspx|downloadArticleFile\.do|type=ArticleFile|/PDFFull/', url, re.I))


def visible_pdf(soup, base, journal):
    meta = soup.select_one('meta[name="citation_pdf_url"][content]')
    if meta:
        url = clean_url(urljoin(base, meta['content']))
        if url and host(url) in allowed_hosts(journal) and is_pdf_link(url):
            return url
    for anchor in soup.select('a[href]'):
        label = anchor.get_text(' ', strip=True)
        url = clean_url(urljoin(base, anchor['href']))
        if (url and host(url) in allowed_hosts(journal) and is_pdf_link(url)
                and re.search(r'全文|PDF|下载|full.?text', label, re.I)
                and not re.search(r'模板|投稿|封面|目录|征稿|指南|样例|下载次数', label)):
            return url
    return ''


class HtmlCatalog:
    """Handle sites that expose real issue and article links in public HTML."""
    def __init__(self):
        self.client = PublicHTTP()

    def close(self):
        self.client.close()

    def issues(self, journal, after=None):
        seeds = list(dict.fromkeys(journal[key] for key in ('archive_url', 'seed_url', 'home') if journal.get(key)))
        visited = set()
        candidates = []
        errors = []
        while seeds and len(visited) < 5:
            entry = seeds.pop(0)
            if entry in visited:
                continue
            visited.add(entry)
            try:
                final, soup = get_soup(self.client, entry, journal)
            except Exception as exc:
                errors.append(exc)
                continue
            label = soup.title.get_text(' ', strip=True) if soup.title else ''
            head = ' '.join([label, soup.get_text(' ', strip=True)[:3300]])
            issues = visible_issue_links(soup, final, journal)
            if len(issues) >= 2 and identity_matches(journal['name'], head):
                # With a previous checkpoint, its presence proves that the
                # inspected listing spans the interval the worker will use.
                covers = after is None or any(issue.order == after for issue in issues)
                candidates.append(IssueIndex(journal['name'], issues, True, covers))
                continue
            links = [link for link in archive_links(soup, final)
                     if link not in visited and host(link) in allowed_hosts(journal)]
            seeds = list(dict.fromkeys(links[:3] + seeds))
        if candidates:
            return max(candidates, key=lambda index: (max(issue.order for issue in index.issues),
                                                       index.covers_recent, len(index.issues)))
        if errors:
            raise errors[-1]
        raise SourceError('HTML 无法确认本刊的近期刊期，需浏览器识别')

    def articles(self, journal, issue):
        final, soup = get_soup(self.client, issue.url, journal)
        visible = soup.get_text(' ', strip=True)
        require_identity(journal['name'], visible[:4000])
        heading = soup.title.get_text(' ', strip=True) if soup.title else ''
        point = issue_coords('', heading) or issue_coords('', visible[:2700])
        if point != issue.order:
            raise SourceError('返回页刊期和选定刊期不一致')
        if host(final) == 'zzs.dufe.edu.cn':
            base_tag = soup.find('base', href=True)
            base = urljoin(final, base_tag['href']) if base_tag else final
            records = []
            for box in soup.select('.MainMagazine-item'):
                title = box.select_one('.MainMagazine-title')
                author = box.select_one('.MainMagazine-text')
                detail = box.select_one('.MainMagazine-link[href]')
                pdf = box.select_one('.MainMagazine-download[href]')
                if title and detail:
                    source = urljoin(base, detail['href'])
                    records.append(Article(title.get_text(' ', strip=True), source=source,
                                           pdf_url=urljoin(base, pdf['href']) if pdf else '',
                                           source_id=urlsplit(source).path,
                                           author=author.get_text(' ', strip=True) if author else ''))
            if records:
                return IssueContents(journal['name'], *issue.order, records)
        region = soup.select_one('#AbstractList, #issueList, .article-list, .articleList, .issue-articles, .jh-list, main')
        region = region if region is not None else soup
        records = {}
        for anchor in region.select('a[href]'):
            label = anchor.get_text(' ', strip=True)
            url = clean_url(urljoin(final, anchor['href']))
            if (not url or host(url) not in allowed_hosts(journal) or len(label) < 6
                    or re.search(r'^(?:摘要|查看|全文|下载|目录|封面|封底|Abstract|PDF)', label, re.I)):
                continue
            if re.search(r'view_abstract\.aspx|/article/(?:id/|doi/)|/Article/Details/|abstract\d+\.shtml|/Y\d{4}/V[^/]+/I\d+/\d+', url, re.I):
                records[url] = Article(label, source=url)
        if not records:
            raise SourceError('单期页面未确认文章列表，需浏览器识别')
        # Expose configured publication navigation as a gap instead of
        # silently marking the first article page complete.
        has_more = any(re.search(r'下一页|next\s*page', a.get_text(' ', strip=True), re.I)
                       for a in region.select('a[href]') if a['href'] not in ('#', 'javascript:;'))
        return IssueContents(journal['name'], *issue.order, list(records.values()), complete=not has_more)

    def download(self, journal, issue, article, destination: Path):
        url = article.pdf_url
        if not url and article.source:
            final, soup = get_soup(self.client, article.source, journal)
            meta = soup.select_one('meta[name="citation_journal_title"][content]')
            require_identity(journal['name'], meta['content'] if meta else soup.get_text(' ', strip=True)[:3700])
            url = visible_pdf(soup, final, journal)
        if not url:
            return False
        with self.client.request(url, allowed_hosts(journal), article.source or issue.url) as response:
            with destination.open('wb') as stream:
                length = 0
                for chunk in response.iter_content(131072):
                    length += len(chunk)
                    if length > 100_000_000:
                        raise SourceError('文件超过100MB，留待核验')
                    stream.write(chunk)
        return True
