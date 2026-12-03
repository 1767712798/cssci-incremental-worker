"""Export the audited machine registry as the CSSCI handoff workbook."""
from collections import Counter
from pathlib import Path
import json

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .registry import HANDOFF_HEADERS, HANDOFF_SHEET


def format_table(sheet, widths, hyperlinks=()):
    sheet.freeze_panes = 'C2'
    sheet.auto_filter.ref = sheet.dimensions
    sheet.row_dimensions[1].height = 25
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    for cell in sheet[1]:
        cell.fill = PatternFill('solid', fgColor='214761')
        cell.font = Font(bold=True, color='FFFFFF')
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            if cell.column in hyperlinks and isinstance(cell.value, str) and cell.value.startswith(('http://', 'https://')):
                cell.hyperlink = cell.value
                cell.style = 'Hyperlink'
            cell.alignment = Alignment(vertical='center', wrap_text=True)
        sheet.row_dimensions[row[0].row].height = 33


def export_workbook(rows, output):
    book = Workbook()
    eligible = [r for r in rows if not r['excluded']]
    excluded = [r for r in rows if r['excluded']]
    counts = Counter(row['status'] for row in eligible)
    scope = book.active
    scope.title = '汇总'
    scope.append(['项目', '期刊数', '说明'])
    scope.append(['CSSCI 原表', len(rows), '按 Excel 序号核对'])
    scope.append(['按 G 列排除', len(excluded), '无下载源、无官网、知网'])
    scope.append(['纳入入口核验', len(eligible), '本交付的采集范围'])
    for status, note in [('已验证', '已从公开网页确认本刊的多期目录'),
                         ('已验证（浏览器）', '已从浏览器渲染结果确认多期目录'),
                         ('候选待核验', '候选入口见 input/journals.json'),
                         ('未确认过刊入口', '交接表保留官网，核验记录见 input/journals.json')]:
        scope.append([status, counts[status], note])
    manual = sum(row.get('seed_verification') == '已人工核实' for row in eligible)
    if manual:
        scope.append(['候选入口人工核实', manual, '与前述状态可重叠，地址和人工标记见 input/journals.json'])
    scope.append(['核验统计来源', None, '统计来自 input/journals.json，交接表保留四列'])
    format_table(scope, [22, 14, 72])
    sheet = book.create_sheet(HANDOFF_SHEET)
    sheet.append(HANDOFF_HEADERS)
    for row in eligible:
        sheet.append([row['id'], row['name'], row['archive_url'], row['home']])
    format_table(sheet, [9, 40, 74, 55], {3, 4})
    skip = book.create_sheet('按G列排除')
    skip.append(['序号', '期刊名称', '原 G 列标记'])
    for row in excluded:
        skip.append([row['id'], row['name'], row['mark']])
    format_table(skip, [10, 47, 22])
    book.save(output)
    book.close()


if __name__ == '__main__':
    import argparse
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('registry', type=Path)
    p.add_argument('output', type=Path)
    args = p.parse_args()
    export_workbook(json.loads(args.registry.read_text(encoding='utf-8-sig')), args.output)
