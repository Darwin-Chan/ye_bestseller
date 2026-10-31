"""Local-only research UI; no production state or model calls."""
from __future__ import annotations

import argparse
import io
import json
import mimetypes
import secrets
import sys
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.sku_annotation_tool import (empty_progress, fingerprint, validate_baseline,
                                       validate_progress)
from bestseller_monitor.sku_grouping import identity

INPUT = ROOT / '.scratch/tool-output/sku-step3-input-20261030/manifest.json'
OUTPUTS = (ROOT / '.scratch/tool-output').resolve()
WEB = ROOT / 'tools/sku_annotation_ui'


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


class App:
    def __init__(self, manifest_path=INPUT):
        self.path = Path(manifest_path).resolve()
        self.manifest = read_json(self.path)
        self.token = secrets.token_urlsafe(32)
        self.baseline = None
        self.baseline_id = None
        self.asset_paths = {m['image_hash']: (self.path.parent / m['asset_path']).resolve()
                            for s in self.manifest['sets'] for m in s['members']}
        for member_hash, path in self.asset_paths.items():
            if not path.is_relative_to(self.path.parent) or not path.is_file():
                raise ValueError('图片路径无效：' + member_hash)
            if sha256(path.read_bytes()).hexdigest() != member_hash:
                raise ValueError('图片哈希不匹配：' + member_hash)

    def load_baseline(self, path):
        self.baseline, self.baseline_id = None, None
        directory = Path(path).resolve()
        if not directory.is_relative_to(OUTPUTS) or not directory.is_dir():
            raise ValueError('结果目录必须在本项目的研究输出目录中')
        frozen, report = read_json(directory / 'frozen.json'), read_json(directory / 'report.json')
        results = [read_json(directory / 'sets' / s['id'] / 'result.json') for s in self.manifest['sets']]
        valid = validate_baseline(self.manifest, frozen, report, results)
        baseline_id = fingerprint({'report': report, 'results': results, 'frozen_fingerprint': frozen.get('fingerprint')})
        self.baseline, self.baseline_id = valid, baseline_id
        return {'baseline_id': baseline_id, 'results': valid,
                'progress': empty_progress(self.manifest, baseline_id)}


def workbook_bytes(app, progress, final):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    validate_progress(app.manifest, app.baseline_id, progress, require_final=final)
    book = Workbook()
    book.remove(book.active)
    sheets = {}
    columns = {
        'annotation_members': ['set_id', 'member_key', 'shop_key', 'offer_id', 'sku_id', 'stratum', 'candidate_source', 'candidate_is_truth', 'program_group_id', 'program_grouping_basis', 'program_matching_state', 'program_context_status', 'reference_group_id', 'reference_status', 'reference_note', 'annotator', 'annotated_at', 'evidence_version'],
        'annotation_boundaries': ['set_id', 'stratum', 'candidate_source', 'left_member_key', 'right_member_key', 'program_task_state', 'program_task_completed', 'program_same', 'program_confidence', 'program_reason', 'reference_relation', 'reference_note', 'annotator', 'annotated_at'],
        'annotation_audit': ['set_id', 'stratum', 'candidate_source', 'candidate_is_truth', 'program_context_displayed', 'candidate_source_displayed', 'merchant_code_displayed', 'current_program_group_displayed', 'program_complete', 'program_unfinished_relation_count', 'program_unfinished_reason', 'complete_group_confirmation', 'undetermined_count', 'annotator', 'annotated_at', 'export_status', 'baseline_fingerprint'],
    }
    for name, headers in columns.items():
        sheet = book.create_sheet(name)
        sheet.append(headers)
        sheet.freeze_panes = 'B2'
        sheet.auto_filter.ref = 'A1:' + sheet.cell(1, len(headers)).coordinate
        for cell in sheet[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='305655')
        for col in sheet.columns:
            sheet.column_dimensions[col[0].column_letter].width = 23
        sheets[name] = sheet

    def append(name, data):
        sheet = sheets[name]
        sheet.append([str(data.get(key, '') if data.get(key) is not None else '') for key in columns[name]])
        for cell in sheet[sheet.max_row]:
            cell.data_type = 's'

    states = {s['id']: s for s in progress['sets']}
    for candidate in app.manifest['sets']:
        sid, state = candidate['id'], states[candidate['id']]
        result = app.baseline[sid]
        members = {identity(m): m for m in result['snapshot']['members']}
        groups = {identity(ref): g for g in result['snapshot']['groups'] for ref in g['members']}
        common = {'set_id': sid, 'stratum': candidate['stratum'], 'candidate_source': candidate['candidate_source']}
        for row in state['members']:
            key, member, group = row['identity'], members[row['identity']], groups[row['identity']]
            append('annotation_members', {**common, **{k: member[k] for k in ('shop_key', 'offer_id', 'sku_id')},
                'member_key': key, 'candidate_is_truth': 'no', 'program_group_id': group['id'],
                'program_grouping_basis': member.get('grouping_basis', ''), 'program_matching_state': member.get('matching_state', ''),
                'program_context_status': 'available' if result['complete'] else 'unfinished',
                'reference_group_id': row['group_id'], 'reference_status': '' if row['status'] == 'pending' else row['status'], 'reference_note': row['reason'],
                'annotator': state['annotator'], 'annotated_at': state['annotated_at'], 'evidence_version': row['evidence_version']})
        boundaries = {tuple(sorted((b['left'], b['right']))): b for b in state['boundaries']}
        task_pairs = set()
        for task in result['snapshot'].get('model_tasks', {}).values():
            refs = task.get('members', [])
            if len(refs) != 2:
                continue
            pair = tuple(sorted(refs))
            task_pairs.add(pair)
            boundary = boundaries.get(pair, {})
            judgment = task.get('result') or {}
            append('annotation_boundaries', {**common, 'left_member_key': pair[0], 'right_member_key': pair[1],
                'program_task_state': task.get('state'), 'program_task_completed': task.get('completed'),
                'program_same': judgment.get('same') if task.get('completed') else None,
                'program_confidence': judgment.get('confidence') if task.get('completed') else None,
                'program_reason': judgment.get('reason') or task.get('reason'),
                'reference_relation': boundary.get('relation'), 'reference_note': boundary.get('reason'),
                'annotator': state['annotator'] if boundary else '', 'annotated_at': state['annotated_at'] if boundary else ''})
        for pair in boundaries.keys() - task_pairs:
            boundary = boundaries[pair]
            append('annotation_boundaries', {**common, 'left_member_key': pair[0], 'right_member_key': pair[1],
                'reference_relation': boundary['relation'], 'reference_note': boundary['reason'],
                'annotator': state['annotator'], 'annotated_at': state['annotated_at']})
        audit = state['display_audit']
        append('annotation_audit', {**common, 'candidate_is_truth': 'no', 'program_context_displayed': audit.get('program', False),
            'candidate_source_displayed': audit.get('candidate_source', False), 'merchant_code_displayed': audit.get('merchant_code', False),
            'current_program_group_displayed': audit.get('program_group', False), 'program_complete': result['complete'],
            'program_unfinished_relation_count': len(result['reasons']), 'program_unfinished_reason': json.dumps(result['reasons'], ensure_ascii=False),
            'complete_group_confirmation': state['confirmed'], 'undetermined_count': sum(r['status'] == 'undetermined' for r in state['members']),
            'annotator': state['annotator'], 'annotated_at': state['annotated_at'],
            'export_status': '最终人工参照' if final else '草稿复核，非最终人工参照', 'baseline_fingerprint': app.baseline_id})
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, data, content_type='application/json; charset=utf-8'):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def check(self):
            host = self.headers.get('Host', '')
            if host not in (f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'):
                raise ValueError('非法访问地址')
            origin = self.headers.get('Origin')
            if origin and origin not in (f'http://127.0.0.1:{self.server.server_port}', f'http://localhost:{self.server.server_port}'):
                raise ValueError('非法访问来源')

        def authorized(self):
            token = self.headers.get('X-Local-Token') or parse_qs(urlsplit(self.path).query).get('token', [''])[0]
            if not secrets.compare_digest(token, app.token):
                raise ValueError('访问令牌无效')

        def do_GET(self):
            try:
                self.check()
                path = urlsplit(self.path).path
                if path in ('/', '/app.js', '/style.css'):
                    name = 'index.html' if path == '/' else path[1:]
                    self.send(200, (WEB / name).read_bytes(), mimetypes.guess_type(name)[0] or 'text/plain')
                elif path == '/api/manifest':
                    self.authorized()
                    self.send(200, json.dumps(app.manifest, ensure_ascii=False).encode())
                elif path.startswith('/asset/'):
                    self.authorized()
                    raw = app.asset_paths[path.removeprefix('/asset/')].read_bytes()
                    from PIL import Image
                    with Image.open(io.BytesIO(raw)) as image:
                        mime = Image.MIME[image.format]
                    self.send(200, raw, mime)
                else:
                    self.send(404, b'not found', 'text/plain')
            except (ValueError, KeyError, OSError) as exc:
                self.send(400, json.dumps({'error': str(exc)}, ensure_ascii=False).encode())

        def do_POST(self):
            try:
                self.check()
                self.authorized()
                length = int(self.headers.get('Content-Length', '0'))
                if length <= 0 or length > 20_000_000:
                    raise ValueError('请求大小无效')
                payload = json.loads(self.rfile.read(length))
                path = urlsplit(self.path).path
                if path == '/api/baseline':
                    response = app.load_baseline(payload['path'])
                    self.send(200, json.dumps(response, ensure_ascii=False).encode())
                elif path in ('/api/validate', '/api/excel'):
                    if app.baseline is None:
                        raise ValueError('程序模型结果尚未导入')
                    if path == '/api/validate':
                        validate_progress(app.manifest, app.baseline_id, payload['progress'], require_final=payload.get('final') is True)
                        self.send(200, b'{"ok":true}')
                    else:
                        data = workbook_bytes(app, payload['progress'], payload.get('final') is True)
                        self.send(200, data, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
                else:
                    self.send(404, b'not found', 'text/plain')
            except (ValueError, KeyError, TypeError, OSError) as exc:
                self.send(400, json.dumps({'error': str(exc)}, ensure_ascii=False).encode())
    return Handler


def main():
    parser = argparse.ArgumentParser(description='本地 SKU 人工标注工具')
    parser.add_argument('--port', type=int, default=0)
    args = parser.parse_args()
    app = App()
    server = ThreadingHTTPServer(('127.0.0.1', args.port), make_handler(app))
    print(f'http://127.0.0.1:{server.server_port}/#{app.token}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
