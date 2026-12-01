import argparse
import base64
import csv
import hashlib
import io
import os
import re
import subprocess
import tempfile
import threading
import unicodedata
import zipfile
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path

from pypdf import PdfReader


FIELDS = ('来源PDF', '发票类型', '发票代码', '发票号码', '开票日期', '购买方', '购买方税号',
          '销售方', '销售方税号', '不含税金额', '税额', '价税合计', '处理状态', '核对说明')
MONEY = r'[−-]?\s*(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}(?![\d.])'
TAX_ID = r'(?<![0-9A-Z])[0-9A-Z]{15,20}(?![0-9A-Z])'
TAX_LABEL = r'统一社会信用代码(?:[ \t]*/[ \t]*纳\s*税\s*人\s*识\s*别\s*号)?|纳\s*税\s*人\s*识\s*别\s*号'
TYPE_PATTERN = (r'航空运输电子客票行程单|铁路电子客票|(?:铁路)?电子发票\([^)]*电子客票[^)]*\)|'
                r'财政电子票据|医疗(?:门诊|住院)收费票据|机动车销售统一发票|二手车销售统一发票|'
                r'电子发票\([^)]+\)|增值税(?:电子)?(?:专用|普通)发票|通用机打发票|通用定额发票')


def capture(pattern, text):
    match = re.search(pattern, text)
    return match[1].strip() if match else ''


def party_tax_ids(text):
    fields = []
    for line in text.splitlines():
        labels = list(re.finditer(TAX_LABEL, line))
        if len(labels) == 1:
            fields.append(line)
        elif len(labels) == 2:
            gap = max(re.compile(r'[ \t]{2,}').finditer(line, labels[0].end(), labels[1].start()),
                      key=lambda match: len(match[0]), default=None)
            if gap:
                fields.extend((line[:gap.start()], line[gap.end():]))
    if len(fields) != 2:
        return '', ''
    ids = [re.findall(TAX_ID, field) for field in fields]
    return tuple(values[0] if len(values) == 1 else '' for values in ids)


def extract(lines):
    text = unicodedata.normalize('NFKC', lines).replace('\u200b', '')
    compact = re.sub(r'\s+', '', text)
    row = {
        '发票类型': capture('(' + TYPE_PATTERN + ')', compact),
        '发票代码': capture(r'(?:发票|票据)代码:?(\d{10,12})(?!\d)', compact),
        '发票号码': capture(r'(?:发票号码|票据号码|电子票号|票据号):?(\d{8,20})(?!\d)', compact),
    }
    issued = re.search(r'(?:开票日期|填开日期|出票日期|开具日期):?(\d{4})[年./-](\d{1,2})[月./-](\d{1,2})(?:日|(?=\D|$))', compact)
    if issued:
        try:
            row['开票日期'] = date(*map(int, issued.groups())).isoformat()
        except ValueError:
            pass

    # Desktop PDF layout preserves the left-to-right order of side-by-side parties.
    # Older invoices usually place the buyer above the seller.
    names = re.findall(r'名[ \t]*称[ \t]*:[ \t]*([^\n]*?)(?=[ \t]{2,}|\n|$)', text)
    if len(names) == 2:
        row['购买方'], row['销售方'] = (name.strip() for name in names)
    for field, label in [('购买方', r'购买方名称|购方名称|付款人名称|付款单位'),
                         ('销售方', r'销售方名称|销方名称|收款单位名称|收款单位|开票单位')]:
        if not row.get(field):
            row[field] = capture(r'(?:' + label + r')[ \t]*:[ \t]*(.+?)(?=[ \t]{2,}|\n|$)', text)
    row['购买方税号'], row['销售方税号'] = party_tax_ids(text)

    grand = capture(r'价\s*税\s*合\s*计[^\n]*(?:小\s*写)[ \t)]*[:¥￥\s]*(' + MONEY + ')', text)
    if not grand:
        grand = capture(r'价\s*税\s*合\s*计[^\n]*?(?<![\d.,])(' + MONEY + r')[ \t]*\([ \t]*小\s*写[ \t]*\)', text)
    if not grand:
        grand = capture(r'价\s*税\s*合\s*计[ \t]*(?:\([ \t]*小\s*写[ \t]*\))?[ \t]*[:¥￥ \t]*(' + MONEY + ')', text)
    special = any(label in row['发票类型'] for label in ('客票', '财政', '医疗', '机打', '定额'))
    if not grand and special:
        amount_suffix = r':?(?:人民币|CNY|RMB)?[:¥￥]*(' + MONEY + ')'
        grand = capture(r'(?:实收金额|合计金额|金额合计|合计\(小写\)|总金额|合计)' + amount_suffix, compact)
        if not grand and '铁路' in row['发票类型']:
            grand = capture(r'票价' + amount_suffix, compact)
    subtotal = re.search(r'(?m)^[ \t]*合[ \t]*计[ \t]*[:¥￥ \t]*(' + MONEY + r')[ \t¥￥]+(' + MONEY + r'|\*{3})[ \t]*$', text)
    if subtotal:
        row['不含税金额'], row['税额'] = subtotal.groups()
    row['价税合计'] = grand
    for key in ('不含税金额', '税额', '价税合计'):
        row[key] = re.sub(r'[,\s]', '', row.get(key, '')).replace('−', '-')
    row['核对说明'] = '；'.join(validate(row))
    return row


def validate(row):
    special = any(label in row.get('发票类型', '') for label in ('客票', '财政', '医疗', '机打', '定额'))
    required = ['发票类型', '发票号码', '开票日期', '价税合计']
    if not special:
        required.extend(('购买方', '销售方', '不含税金额', '税额'))
    missing = [key for key in required if not row.get(key)]
    notes = ['未识别' + '、'.join(missing)] if missing else []
    if all(row[k] for k in ('不含税金额', '税额', '价税合计')) and row['税额'] != '***':
        if Decimal(row['不含税金额']) + Decimal(row['税额']) != Decimal(row['价税合计']):
            notes.append('不含税金额加税额与价税合计不一致')
    return notes


def ocr_pages(data, indices):
    import pypdfium2 as pdfium

    command = Path(__file__).with_name('ocr.ps1').read_text(encoding='utf-8')
    with pdfium.PdfDocument(data) as document:
        for index in indices:
            with closing(document[index]) as page:
                scale = min(3.5, 3000 / max(page.get_size()))
                with closing(page.render(scale=scale, rev_byteorder=True)) as bitmap:
                    with io.BytesIO() as png:
                        bitmap.to_pil().save(png, format='PNG')
                        encoded = base64.b64encode(png.getvalue())
            result = subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                input=encoded, capture_output=True, timeout=45, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode:
                raise ValueError('Windows 中文 OCR 不可用，请检查简体中文 OCR 语言功能')
            recognized = unicodedata.normalize('NFKC', result.stdout.decode('utf-8'))
            recognized = re.sub(r'(?<=\d)[ \t]*[·.][ \t]*(?=\d{2}\b)', '.', recognized)
            yield re.sub(r'(?<=[\u3400-\u9fff():]) (?=[\u3400-\u9fff():])', '', recognized)


def quality(row):
    return (not row['核对说明'], bool(row.get('发票号码')), bool(row.get('价税合计')),
            sum(bool(row.get(key)) for key in FIELDS[1:-2]))


def reconcile_text(layout, plain):
    identity = ('发票代码', '发票号码')
    critical = (*identity, '开票日期', '不含税金额', '税额', '价税合计')
    conflicts = [key for key in critical if layout.get(key) and plain.get(key) and layout[key] != plain[key]]
    base, alternate = sorted((layout, plain), key=quality, reverse=True)
    result = base.copy()
    if not conflicts and layout.get('发票号码') and layout['发票号码'] == plain.get('发票号码'):
        # The common number anchors fields to the same invoice on this page.
        for key in FIELDS[1:-2]:
            if not result.get(key) and alternate.get(key):
                result[key] = alternate[key]
    for key in conflicts:
        result[key] = ''
    notes = validate(result)
    if conflicts:
        notes.append('PDF 两种文字提取结果不一致，请核对' + '、'.join(conflicts))
    result['核对说明'] = '；'.join(notes)
    return result


def read_pdf(data):
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(''):
        raise ValueError('PDF 需要密码')
    pages = []
    for page in reader.pages:
        try:
            layout = extract(page.extract_text(extraction_mode='layout') or '')
        except Exception:
            layout = extract('')
        try:
            plain = extract(page.extract_text() or '')
        except Exception:
            plain = extract('')
        pages.append(reconcile_text(layout, plain))
    if not pages:
        raise ValueError('PDF 无可读取页面')
    indices = [i for i, row in enumerate(pages)
               if '两种文字提取结果不一致' not in row['核对说明']
               and (not row.get('发票号码') or not row.get('价税合计'))]
    if indices:
        try:
            for index, text in zip(indices, ocr_pages(data, indices)):
                candidate = extract(text)
                if quality(candidate) > quality(pages[index]):
                    candidate['核对说明'] = '；'.join(filter(None, (candidate['核对说明'], '含 OCR 识别，请对照票面')))
                    pages[index] = candidate
        except (ImportError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            if len(indices) == len(pages) and not any(row.get('发票号码') or row.get('价税合计') for row in pages):
                raise ValueError('未识别票面，离线 OCR 未能运行')
    distinct = {(row['发票代码'], row['发票号码']) for row in pages if row['发票号码']}
    if len(distinct) > 1:
        raise ValueError('一个 PDF 内识别到多张发票，请拆分后转换')
    return max(pages, key=quality)


def read_zip(source, buyer_tax_id=''):
    buyer_tax_id = unicodedata.normalize('NFKC', buyer_tax_id).strip().upper()
    if buyer_tax_id and not re.fullmatch(TAX_ID, buyer_tax_id):
        raise ValueError('请输入 15 至 20 位字母或数字组成的购方税号。')
    rows = []
    groups = {}
    files = {}
    with zipfile.ZipFile(source) as archive:
        entries = [item for item in archive.infolist()
                   if not item.is_dir() and item.filename.lower().endswith('.pdf')
                   and '__MACOSX' not in item.filename.split('/')
                   and not item.filename.split('/')[-1].startswith('._')]
        if not entries:
            raise ValueError('ZIP 中没有 PDF 文件。')
        for item in entries:
            row = {'来源PDF': item.filename}
            try:
                if item.file_size > 50 * 1024 * 1024:
                    raise ValueError('PDF 大于 50 MB')
                # Read into memory so ZIP paths never become filesystem paths.
                data = archive.read(item)
                files.setdefault(hashlib.sha256(data).digest(), []).append(row)
                row.update(read_pdf(data))
            except Exception as exc:
                row['核对说明'] = str(exc).splitlines()[0][:200] if str(exc).strip() else type(exc).__name__
            if row.get('发票号码'):
                key = (row.get('发票代码', ''), row['发票号码'])
                groups.setdefault(key, []).append(row)
            if buyer_tax_id and row.get('购买方税号') != buyer_tax_id:
                note = '购方税号与指定税号不一致' if row.get('购买方税号') else '缺少购方税号，无法与指定税号核对'
                add_note(row, note)
            rows.append(row)
    for duplicates in groups.values():
        if len(duplicates) > 1:
            for row in duplicates:
                add_note(row, '疑似重复发票')
    for duplicates in files.values():
        if len(duplicates) > 1:
            for row in duplicates:
                add_note(row, 'ZIP 中有内容完全相同的 PDF')
    for row in rows:
        row['处理状态'] = '待核对' if row['核对说明'] else '已提取'
    return rows


def add_note(row, note):
    row['核对说明'] = '；'.join(filter(None, (row.get('核对说明'), note)))


def csv_value(value):
    # Keep signed amounts numeric while protecting spreadsheet users from formula cells.
    if value.lstrip().startswith(('=', '+', '-', '@')) and not re.fullmatch(r'-\d+\.\d{2}', value):
        return "'" + value
    if value.startswith(('\t', '\r', '\n')):
        return "'" + value
    return value


def convert(source, destination, buyer_tax_id=''):
    if Path(source).resolve() == Path(destination).resolve():
        raise ValueError('CSV 输出路径必须与 ZIP 路径不同。')
    rows = read_zip(source, buyer_tax_id)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8-sig', newline='', delete=False,
                                         dir=Path(destination).resolve().parent) as output:
            temporary = Path(output.name)
            writer = csv.writer(output)
            writer.writerow(FIELDS)
            writer.writerows([csv_value(row.get(key, '')) for key in FIELDS] for row in rows)
        os.replace(temporary, destination)
    except PermissionError as exc:
        raise ValueError('无法保存 CSV。若文件在 Excel 中打开，请关闭后重试，或另选文件名。') from exc
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return len(rows), sum(row['处理状态'] == '待核对' for row in rows)


def gui():
    import queue
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title('发票报账 · ZIP 转 CSV')
    root.minsize(480, 165)
    frame = ttk.Frame(root, padding=24)
    frame.pack(fill='both', expand=True)
    ttk.Label(frame, text='发票 ZIP 转报账 CSV', font=('Microsoft YaHei UI', 16)).pack(anchor='w')
    ttk.Label(frame, text='报账单位购方税号（选填）').pack(anchor='w', pady=(10, 2))
    buyer = ttk.Entry(frame, width=28)
    buyer.pack(anchor='w')
    status = tk.StringVar(value='请选择包含 PDF 发票的 ZIP 文件。')
    ttk.Label(frame, textvariable=status, wraplength=440).pack(anchor='w', pady=(10, 12))
    results = queue.Queue()

    def run(source, destination, buyer_tax_id):
        try:
            results.put(convert(source, destination, buyer_tax_id))
        except Exception as exc:
            results.put(exc)

    def poll():
        try:
            result = results.get_nowait()
        except queue.Empty:
            root.after(100, poll)
            return
        button.config(state='normal')
        buyer.config(state='normal')
        if isinstance(result, Exception):
            status.set('转换失败，请检查文件后重试。')
            messagebox.showerror('转换失败', str(result), parent=root)
            return
        count, review = result
        status.set(f'已生成 CSV，共 {count} 份 PDF，{review} 份待核对。')

    def choose():
        source = filedialog.askopenfilename(parent=root, filetypes=[('ZIP 压缩文件', '*.zip')])
        if not source:
            return
        destination = filedialog.asksaveasfilename(parent=root, defaultextension='.csv',
                                                   filetypes=[('CSV 文件', '*.csv')],
                                                   initialdir=str(Path(source).parent),
                                                   initialfile=Path(source).stem + '-报账.csv')
        if destination:
            buyer_tax_id = buyer.get()
            button.config(state='disabled')
            buyer.config(state='disabled')
            status.set('正在本机读取发票并生成 CSV…')
            threading.Thread(target=run, args=(source, destination, buyer_tax_id), daemon=True).start()
            root.after(100, poll)

    button = ttk.Button(frame, text='选择发票 ZIP…', command=choose)
    button.pack(anchor='w')
    root.mainloop()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='在本机将发票 ZIP 转为报账 CSV')
    parser.add_argument('zip', nargs='?')
    parser.add_argument('csv', nargs='?')
    parser.add_argument('--buyer-tax-id', default='', help='可选的报账单位购方税号')
    args = parser.parse_args()
    if args.zip and args.csv:
        count, review = convert(args.zip, args.csv, args.buyer_tax_id)
        print(f'已导出 {count} 条，待核对 {review} 条。')
    elif args.zip or args.csv or args.buyer_tax_id:
        parser.error('请同时提供 ZIP 和 CSV 路径。')
    else:
        gui()
