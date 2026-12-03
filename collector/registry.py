"""Read the CSSCI sheet and discover candidate archive landing pages."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from openpyxl import load_workbook

from .network import AccessRestricted, PublicHTTP, clean_url, host


EXCLUDED = {'无下载源', '无官网', '知网'}
HANDOFF_SHEET = 'CSSCI过刊入口'
HANDOFF_HEADERS = ('序号', '期刊名称', '过刊浏览地址', '官方网站')
ARCHIVE_LABEL = re.compile(r'过刊|往期|历年(?:期刊|目录|刊期|回顾)|历史期刊|全部期刊|所有期刊|刊期索引|刊期浏览|期刊归档|期刊总目|出版历程|期刊回顾|过往期刊|back[ -]?issues|past[ -]?issues|archive[s]?|過刊|歷期|歷年期刊|歷年卷期', re.I)
ARCHIVE_ROUTE = re.compile(r'HistoryBrowsing|show(?:TenYear)?OldVolumn|issue_browser|issue/archive|archive[_/-]|/archive(?:[.?#/]|$)|issue/browser|dlistnum|allPeriodical|BrowsePeriodical|/(?:gkll|qkll|qbqk|past-issues)(?:[._?#/]|$)|tp=gklb|type=backissue', re.I)
ISSUE_ROUTE = re.compile(r'\bIssueId=|volumn_\d+|quarter_id=|[?&](?:issueNo|viid)=|/V\d+/I\d+(?:[?#/]|$)|/article/(?:issue/)?(?:19|20)\d{2}[_/]|/issues?/\d{4}[/_-]', re.I)
ISSUE_TEXT = re.compile(r'(?:19|20)\d{2}\s*年?\s*(?:第\s*)?\d{1,2}\s*期|(?:第\s*)?\d{1,2}\s*期|\bNo\.?\s*\d{1,2}\b', re.I)
YEAR = re.compile(r'\b(?:19|20)\d{2}\b')
GUARD = re.compile(r'/_guard/|captcha-container|请填写验证码|请输入验证码|请完成安全验证|人机验证|访问过于频繁', re.I)
NOT_FOUND = re.compile(r'^(?:404|403|502|网站维护|网页不存在|页面不存在|您访问的页面不存在)', re.I)


def read_rows(workbook, *, allow_handoff=False):
    book = load_workbook(workbook, read_only=True, data_only=True)
    try:
        if 'CSSCI' in book.sheetnames:
            sheet = 'CSSCI'
        elif allow_handoff and HANDOFF_SHEET in book.sheetnames:
            sheet = HANDOFF_SHEET
        else:
            names = f'「CSSCI」或「{HANDOFF_SHEET}」' if allow_handoff else '原始名单的「CSSCI」'
            raise ValueError(f'Excel 需要包含{names}工作表')
        rows = iter(book[sheet].values)
        header = tuple(str(value or '').strip() for value in next(rows, ()))
        required = HANDOFF_HEADERS if sheet == HANDOFF_SHEET else ('序号', '期刊名称', '官方网站', '是否下载')
        missing = [name for name in required if name not in header]
        if missing:
            raise ValueError(f'「{sheet}」工作表缺少列：{"、".join(missing)}')
        indices = {name: header.index(name) for name in required}
        entry_index = next((i for i, name in enumerate(header) if name.lower().startswith('最新一期url')), None)
        platform_idx = header.index('期刊使用的网站') if '期刊使用的网站' in header else None
        output = []
        for cells in rows:
            number = cells[indices['序号']]
            name = str(cells[indices['期刊名称']] or '').strip()
            if not isinstance(number, int) or not name:
                continue
            row = {'id': number, 'name': name, 'home': clean_url(cells[indices['官方网站']])}
            if sheet == HANDOFF_SHEET:
                output.append(dict(row, archive_url=clean_url(cells[indices['过刊浏览地址']])))
                continue
            mark = str(cells[indices['是否下载']] or '').strip()
            if entry_index is not None or not allow_handoff:
                row['excel_entry'] = clean_url(cells[entry_index]) if entry_index is not None else ''
            if platform_idx is not None or not allow_handoff:
                row['platform'] = str(cells[platform_idx] or '').strip() if platform_idx is not None else ''
            output.append(dict(row, mark=mark, excluded=mark in EXCLUDED))
        if len({row['id'] for row in output}) != len(output):
            raise ValueError('CSSCI 序号重复')
        return output
    finally:
        book.close()


def archive_links(soup, url):
    base = soup.find('base', href=True)
    base_url = urljoin(url, base['href']) if base else url
    links = []
    for anchor in soup.find_all('a', href=True):
        target = clean_url(urljoin(base_url, anchor['href']))
        if not target:
            continue
        label = ' '.join(filter(None, (anchor.get_text(' ', strip=True), anchor.get('title'), anchor.get('aria-label'))))
        if ARCHIVE_LABEL.search(label):
            links.append((2, target))
        elif ARCHIVE_ROUTE.search(target):
            links.append((1, target))
    return list(dict.fromkeys(target for _, target in sorted(links, key=lambda item: -item[0])))


def identity_text(value):
    return re.sub(r'[^\w\u4e00-\u9fff]', '', value).lower()


def identity_matches(expected_name, page_text):
    expected = identity_text(expected_name)
    visible = identity_text(page_text)
    variants = {expected}
    for edition in ('哲学社会科学版', '人文社会科学版', '社会科学版'):
        if expected.endswith(edition):
            base = expected.removesuffix(edition)
            if base:
                variants.update(base + short for short in ('社会科学版', '社科版'))
            break
    return any(variant and variant in visible for variant in variants)


def assess_page(name, final, content, charset, from_nav=False):
    soup = BeautifulSoup(content, 'html.parser', from_encoding=charset)
    title = soup.title.get_text(' ', strip=True) if soup.title else ''
    if NOT_FOUND.search(title):
        raise RuntimeError('页面标题显示访问失败')
    if GUARD.search(str(soup)):
        raise AccessRestricted('页面要求验证码或安全验证')
    visible = soup.get_text(' ', strip=True)
    lead = [' '.join(visible[:4200].split()), title]
    lead.extend([x.get('content', '') for x in soup.select('meta[name="citation_journal_title"],meta[property="og:site_name"]')])
    identity = identity_matches(name, ' '.join(lead))
    issue_links = set()
    issue_urls = set()
    for anchor in soup.find_all('a', href=True):
        label = anchor.get_text(' ', strip=True)
        href = clean_url(urljoin(final, anchor['href']))
        if href and re.search(r'/Y\d{4}/V[^/]+/I\d+/\d+', urlsplit(href).path, re.I):
            continue
        short_issue_label = len(label) <= 25 and ISSUE_TEXT.search(label)
        if href and (ISSUE_ROUTE.search(href) or short_issue_label):
            issue_links.add((label, href))
            issue_urls.add(href)
    distinct = len(issue_urls)
    years = set(YEAR.findall(visible))
    is_listing = bool(ARCHIVE_ROUTE.search(final) or ARCHIVE_LABEL.search(title) or from_nav)
    if identity and (distinct >= 2 or is_listing and len(years) >= 2 and len(set(ISSUE_TEXT.findall(visible))) >= 2):
        return soup, '已验证', f'页面确认刊名，发现 {distinct} 个刊期链接'
    if is_listing and (identity or distinct >= 2 or from_nav):
        return soup, '候选待核验', '发现过刊入口，需用浏览器确认刊名或刊期列表'
    return soup, '', ''


def scan_one(row, old_plan, verified):
    result = dict(row, archive_url='', seed_url='', status='', evidence='')
    if row['excluded']:
        return dict(result, status='按G列排除', evidence=row['mark'])
    if verified.get(row['id']):
        prior = verified[row['id']]
        return dict(result, archive_url=prior['url'], seed_url=prior['url'], status='已验证（浏览器）', evidence=prior['evidence'])
    prior = clean_url(old_plan.get('archive_url'))
    known = [row['excel_entry'], prior, row['home']]
    known = list(dict.fromkeys(url for url in known if url and not re.search(r'cnki\.(?:net|com\.cn)|chinajournal\.net\.cn', urlsplit(url).netloc, re.I)))
    allowed = {host(url) for url in known}
    nav = set()
    seen = set()
    client = PublicHTTP(read_timeout=8)
    best = None
    errors = []
    try:
        queue = known[:]
        while queue and len(seen) < 4:
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            try:
                final, content, charset = client.page(url, allowed)
                if urlsplit(url).fragment and not urlsplit(final).fragment and host(final) == host(url):
                    final += '#' + urlsplit(url).fragment
                soup, status, evidence = assess_page(row['name'], final, content, charset, url in nav)
                if status == '已验证':
                    return dict(result, archive_url=final, seed_url=final, status=status, evidence=evidence)
                if status and not best:
                    best = (final, evidence)
                candidates = [item for item in archive_links(soup, final) if host(item) in allowed and item not in seen]
                nav.update(candidates)
                queue = list(dict.fromkeys(candidates[:2] + queue))
            except Exception as exc:
                errors.append(f'{urlsplit(url).hostname}: {str(exc)[:145]}')
        if best:
            return dict(result, seed_url=best[0], status='候选待核验', evidence=best[1])
        candidate = next((url for url in known if ARCHIVE_ROUTE.search(url)), '')
        if not candidate and nav:
            candidate = sorted(nav)[0]
        if candidate:
            return dict(result, seed_url=candidate, status='候选待核验', evidence='；'.join(errors)[:480] or '原表或官网提供候选地址，暂未确认多期列表')
        return dict(result, seed_url=known[0] if known else '', status='未确认过刊入口',
                    evidence='；'.join(errors)[:480] or '页面暂未找到可核验的过刊总目录')
    finally:
        client.close()


def historical_plans(root):
    if not root:
        return {}
    result = {}
    for file in Path(root).glob('*/_crawl/site_plan.json'):
        try:
            plan = json.loads(file.read_text(encoding='utf-8-sig'))
            if plan.get('name') == file.parent.parent.name:
                result[identity_text(plan['name'])] = plan
        except (OSError, ValueError):
            continue
    return result


def scan_workbook(workbook, output, prior_root, workers=12):
    rows = read_rows(workbook)
    prior = historical_plans(prior_root)
    output = Path(output)
    temp = output.with_suffix('.jsonl')
    verified = {1: {'url': 'https://ahdxzsb.ahu.edu.cn/#/dlistnum',
                    'evidence': '过刊目录按年展示刊期，浏览器打开2026年第5期（120）和第4期（119）'}}
    verified = {row['id']: verified[row['id']] for row in rows if row['id'] in verified and
                host(row['home']) == 'ahdxzsb.ahu.edu.cn' and identity_text(row['name']).startswith('安徽大学学报')}
    completed = {}
    if temp.exists():
        for line in temp.read_text(encoding='utf-8').splitlines():
            try:
                record = json.loads(line)
                completed[record['id']] = record
            except ValueError:
                continue
    pending = [row for row in rows if not all(completed.get(row['id'], {}).get(key) == value for key, value in row.items())]
    with ThreadPoolExecutor(max_workers=workers) as pool, temp.open('a', encoding='utf-8') as stream:
        jobs = [pool.submit(scan_one, row, prior.get(identity_text(row['name']), {}), verified) for row in pending]
        for future in as_completed(jobs):
            result = future.result()
            completed[result['id']] = result
            stream.write(json.dumps(result, ensure_ascii=False) + '\n')
            stream.flush()
            if len(completed) % 25 == 0:
                print(f'{len(completed)}/{len(rows)}', flush=True)
    output.write_text(json.dumps([completed[row['id']] for row in rows], ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    import argparse
    p = argparse.ArgumentParser(description='核验 CSSCI 过刊入口')
    p.add_argument('workbook')
    p.add_argument('output')
    p.add_argument('--prior-root')
    p.add_argument('--workers', type=int, default=12, choices=range(1, 17))
    args = p.parse_args()
    scan_workbook(args.workbook, args.output, args.prior_root, args.workers)
