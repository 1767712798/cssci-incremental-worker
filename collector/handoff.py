"""Read structured public catalog observations from a separate browser/model task."""
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
import json
import os
import shutil

from .catalog import Article, HtmlCatalog, Issue, IssueContents, IssueIndex, require_identity
from .network import AccessRestricted, SourceError


CHINA_TIME = timezone(timedelta(hours=8))
MAX_PDF_BYTES = 100_000_000


class JsonCatalog(HtmlCatalog):
    def __init__(self, folder):
        super().__init__()
        self.folder = Path(folder).resolve()
        self.observations = {}

    def supports(self, journal):
        return (self.folder / f'{journal["id"]}.json').exists()

    def issues(self, journal, after=None):
        file = (self.folder / f'{journal["id"]}.json').resolve()
        if not file.is_relative_to(self.folder):
            raise SourceError('目录交接文件超出结果目录')
        if not file.exists():
            raise SourceError('本刊尚无模型或浏览器输出')
        if file.stat().st_size > 12_000_000:
            raise SourceError('目录输出文件超过大小限制')
        try:
            data = json.loads(file.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as exc:
            raise SourceError('目录交接文件无法读为 JSON') from exc
        if not isinstance(data, dict):
            raise SourceError('目录交接文件需要包含 JSON 对象')
        if data['journal_id'] != journal['id']:
            raise SourceError('目录结果的期刊序号与任务不符')
        require_identity(journal['name'], data['journal'])
        try:
            stamp = datetime.fromisoformat(data.get('observed_at'))
        except (TypeError, ValueError) as exc:
            raise SourceError('observed_at 缺失或无效，请填写 ISO 8601 日期时间') from exc
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=CHINA_TIME)
        age = datetime.now(timezone.utc) - stamp
        if not -timedelta(minutes=5) <= age <= timedelta(hours=48):
            raise SourceError('目录结果的观察时间超出有效范围')
        if data.get('access_restricted') is True:
            raise AccessRestricted('目录识别模块报告源站访问限制')
        issues = [Issue(year=row['year'], number=row['issue'], url=row.get('url', ''),
                        volume=str(row.get('volume', ''))) for row in data['issues']]
        self.observations[journal['id']] = data
        return IssueIndex(data['journal'], issues, data.get('confirmed') is True, data.get('covers_recent') is True)

    def articles(self, journal, issue):
        data = self.observations[journal['id']]
        rows = [row for row in data['issues'] if (row['year'], row['issue']) == issue.order]
        if len(rows) != 1 or 'articles' not in rows[0]:
            raise SourceError('交接文件缺少所选刊期的文章目录')
        row = rows[0]
        fields = set(Article.__dataclass_fields__)
        articles = [Article(**{key: value for key, value in item.items() if key in fields}) for item in row['articles']]
        return IssueContents(data['journal'], *issue.order, articles, row.get('complete') is True)

    def download(self, journal, issue, article, destination):
        if not article.pdf_file:
            return super().download(journal, issue, article, destination)
        if not isinstance(article.pdf_file, str):
            raise SourceError('pdf_file 必须是相对 PDF 路径')
        relative = PurePosixPath(article.pdf_file)
        if ('\\' in article.pdf_file or ':' in article.pdf_file or relative.is_absolute()
                or '..' in relative.parts or relative.suffix.lower() != '.pdf'):
            raise SourceError('pdf_file 必须指向本刊交接目录中的相对 PDF 路径')
        base = self.folder / 'files' / str(journal['id'])
        source = (base / relative).resolve()
        if not source.is_relative_to(base) or not source.is_file():
            raise SourceError('本刊交接目录找不到已下载的 PDF')
        if not 16 <= source.stat().st_size <= MAX_PDF_BYTES:
            raise SourceError('浏览器交接 PDF 大小不符合要求')
        shutil.copyfile(source, destination)
        return True


def build(browser_channel=None):
    folder = os.environ.get('CSSCI_MODEL_RESULTS', 'model-results')
    return JsonCatalog(folder)
