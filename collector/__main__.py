"""Command line entry point for one collection run."""
import argparse
from collections import Counter
from importlib import import_module
import json
from pathlib import Path

from filelock import FileLock, Timeout

from .catalog import HtmlCatalog
from .network import AccessRestricted, SourceError, host
from .registry import EXCLUDED, identity_text, read_rows
from .worker import State, Worker, brief, utcnow, write_report


def registry(path, workbook=None):
    original = json.loads(path.read_text(encoding='utf-8-sig'))
    by_id = {row['id']: row for row in original}
    if len(by_id) != len(original):
        raise ValueError('入口清单中 CSSCI 序号重复')
    if workbook is None:
        return original
    merged = []
    for row in read_rows(workbook, allow_handoff=True):
        old = by_id.get(row['id'], {})
        if 'archive_url' in row:
            if not old or identity_text(old['name']) != identity_text(row['name']):
                raise ValueError(f'交接表序号 {row["id"]} 与 --registry 中的期刊不一致，请使用同批入口清单')
            entry = dict(old, **row)
            if row['archive_url'] and row['archive_url'] != old.get('archive_url'):
                entry['seed_url'] = row['archive_url']
                entry.pop('seed_verification', None)
            merged.append(entry)
        elif all(key not in row or old.get(key) == row[key] for key in ('name', 'home', 'excel_entry')):
            merged.append(dict(old, **row))
        else:
            merged.append(dict(row, archive_url='', seed_url=row.get('excel_entry') or row['home']))
    return merged


def provider_factory(spec):
    module, colon, name = spec.partition(':')
    if not colon:
        raise ValueError('目录识别入口格式应为 package.module:factory')
    return getattr(import_module(module), name)


def reader_for(journal, readers, factory=None, browser_channel=None):
    if factory:
        if 'external' not in readers:
            readers['external'] = factory(browser_channel=browser_channel)
        external = readers['external']
        supports = getattr(external, 'supports', None)
        if not callable(supports) or supports(journal):
            return external
    if host(journal.get('archive_url') or '') == 'ahdxzsb.ahu.edu.cn':
        if 'ahu' not in readers:
            from .browser import AhuCatalog
            readers['ahu'] = AhuCatalog(channel=browser_channel)
        return readers['ahu']
    if 'html' not in readers:
        readers['html'] = HtmlCatalog()
    return readers['html']


def run(args):
    rows = registry(args.registry, args.workbook)
    selected = [row for row in rows if not row.get('excluded') and str(row.get('mark', '')).strip() not in EXCLUDED]
    if args.id:
        wanted = set(args.id)
        selected = [row for row in selected if row['id'] in wanted]
        unknown = wanted - {row['id'] for row in selected}
        if unknown:
            raise ValueError(f'指定序号已排除或不存在: {sorted(unknown)}')
    args.data.mkdir(parents=True, exist_ok=True)
    factory = provider_factory(args.resolver) if args.resolver else None
    readers = {}
    report = {'started_at': utcnow(), 'selected': len(selected), 'inspect_only': args.inspect, 'journals': []}
    archive = args.data / 'reports'
    with FileLock(args.data / 'worker.lock', timeout=0):
        state = State(args.data)
        try:
            for journal in selected:
                try:
                    source = journal.get('archive_url') or journal.get('seed_url') or journal.get('home')
                    if not source:
                        raise SourceError('未配置可打开的期刊入口')
                    reader = reader_for(journal, readers, factory, args.browser_channel)
                    result = Worker(state, reader, recent=args.recent).collect(journal, inspect_only=args.inspect)
                except Exception as exc:
                    result = {'id': journal['id'], 'name': journal['name'],
                              'status': '访问受限' if isinstance(exc, AccessRestricted) else '需复核',
                              'error': brief(exc)}
                report['journals'].append(result)
                print(json.dumps(result, ensure_ascii=False), flush=True)
                write_report(archive / 'latest.json', report)
        finally:
            for reader in readers.values():
                if callable(getattr(reader, 'close', None)):
                    reader.close()
            state.close()
        report['finished_at'] = utcnow()
        report['status_counts'] = dict(Counter(item['status'] for item in report['journals']))
        write_report(archive / 'latest.json', report)
        stamp = report['started_at'].replace(':', '').replace('+', '_')
        write_report(archive / f'run_{stamp}.json', report)
    return 2 if any(item['status'] in ('访问受限', '需复核', '有缺口') for item in report['journals']) else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry', type=Path, default=Path('input/journals.json'))
    parser.add_argument('--workbook', type=Path, help='读取原始 CSSCI 工作表，或与 --registry 配套的四列交接表')
    parser.add_argument('--data', type=Path, default=Path('data'))
    parser.add_argument('--id', type=int, action='append', help='只处理指定 CSSCI 序号，可多次传入')
    parser.add_argument('--recent', type=int, choices=range(1, 13), default=2)
    parser.add_argument('--inspect', action='store_true', help='只识别目录，输出目标刊期')
    parser.add_argument('--resolver', help='可插拔目录识别实现 package.module:factory')
    parser.add_argument('--browser-channel', help='使用本机已安装的 Chrome 或 Edge 作本地测试')
    args = parser.parse_args()
    try:
        return run(args)
    except Timeout:
        parser.exit(3, '数据目录已有采集进程；本次未启动。\n')
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    import sys
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    raise SystemExit(main())
