#!/usr/bin/env python3
"""Generate a one-page PDF and probe live MinerU through MCP, without KB writes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import runpy
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import fitz
from reportlab.pdfgen import canvas

HERE = Path(__file__).resolve().parent
REPO = next(p for p in HERE.parents if (p / 'scripts/mcp_call.py').is_file())


def call(tool: str, args: dict) -> dict:
    try:
        proc = subprocess.run([sys.executable, '-I', '-X', 'utf8', str(REPO / 'scripts/mcp_call.py'),
                               tool, json.dumps(args), '--raw'], cwd=REPO, capture_output=True,
                              encoding='utf-8', timeout=12, check=True)
        return json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {'success': False, 'transport_error': type(exc).__name__}


def main() -> int:
    out = HERE / ('parse-' + uuid.uuid4().hex[:10])
    out.mkdir()
    pdf = out / 'hmrs-20261211-life-mineru-probe.pdf'
    phrase = 'A fictional museum records an amber dial with seven petals.'
    c = canvas.Canvas(str(pdf), pagesize=(612, 792), invariant=1)
    c.setTitle('HMRS synthetic parsing specimen')
    c.setAuthor('HMRS experiment')
    c.setCreator('HMRS experiment runner')
    c.setSubject('Single-page fixture; no real corpus content')
    c.setFont('Helvetica-Bold', 17)
    c.drawString(72, 720, 'Synthetic archival specimen')
    c.setFont('Helvetica', 12)
    c.drawString(72, 685, phrase)
    c.drawString(72, 665, 'The inventory label reads: Amber ceramic dial, specimen 7342.')
    c.drawString(72, 645, 'This sample exists solely to verify end-to-end parsing.')
    c.showPage()
    c.save()
    with fitz.open(pdf) as doc:
        assert len(doc) == 1 and phrase in doc[0].get_text()

    start = time.monotonic()

    def record(kind: str, **kwargs: object) -> None:
        item = dict(kind=kind, utc=datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                    elapsed_s=round(time.monotonic() - start, 3), **kwargs)
        with (out / 'parse.jsonl').open('a', encoding='utf-8') as f:
            f.write(json.dumps(item) + '\n')

    record('fixture', filename=pdf.name, page_count=1, sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(),
           byte_count=pdf.stat().st_size, requested_ocr=True, poll_budget_s=80)
    status = call('kb_project_status', {})
    health = call('backend_status', {}).get('mineru_status', {})
    record('preflight', ready=status.get('ready'), mineru={k: health.get(k) for k in ('available', 'running', 'mode', 'effective_mode')})
    if status.get('ready') is not True or health.get('available') is not True:
        record('outcome', status='preflight_blocked', completed=0, planned=1)
        return 1
    task = call('parse_doc', {'file_path': str(pdf), 'use_ocr': True})
    task_id = task.get('task_id')
    record('submit', success=task.get('success'), task_id=task_id, transport_error=task.get('transport_error'))
    state = 'submission_failed'
    completed = False
    if task_id:
        deadline = time.monotonic() + 80
        state = 'poll_budget_exhausted'
        while time.monotonic() < deadline:
            r = call('parse_task_status', {'task_id': task_id})
            q = r.get('result') or {}
            st = r.get('status')
            path = Path(q['markdown_path']) if q.get('markdown_path') else None
            body = path.read_text(encoding='utf-8-sig') if path and path.is_file() else None
            phrase_found = phrase.casefold() in ' '.join(body.split()).casefold() if body is not None else None
            record('poll', success=r.get('success'), status=st, result_success=q.get('success'),
                   markdown_chars=q.get('markdown_length') or q.get('markdown_chars'), image_count=q.get('image_count'),
                   parse_method=q.get('parse_method'), content_marker_match=phrase_found,
                   has_error=bool(r.get('error') or q.get('error')), transport_error=r.get('transport_error'))
            if st == 'done':
                completed = q.get('success') is True and phrase_found is True
                state = 'verified' if completed else 'unverified_result'
                break
            if st in ('error', 'failed') or (r.get('success') is False and not r.get('transport_error')):
                state = 'endpoint_error'
                break
            time.sleep(2)
    record('outcome', status=state, completed=int(completed), planned=1)
    print(f'{out.name}: {state}')
    return int(not completed)


def save_probe(parse_dir: str) -> int:
    """Replay the verified synthetic parse into a fresh owned leaf, by actual path."""
    if not re.fullmatch(r'parse-[a-f0-9]{10}', parse_dir):
        raise ValueError('Use a parse-* directory created by this runner')
    fixture = 'hmrs-20261211-life-mineru-probe.pdf'
    phrase = 'A fictional museum records an amber dial with seven petals.'
    old = HERE / parse_dir
    events = [json.loads(x) for x in (old / 'parse.jsonl').read_text(encoding='utf-8').splitlines()]
    if events[-1].get('status') != 'verified' or events[0].get('filename') != fixture:
        raise ValueError('Refusing to save unverified input')
    if hashlib.sha256((old / fixture).read_bytes()).hexdigest() != events[0]['sha256']:
        raise ValueError('PDF digest changed')
    task_id = next(x['task_id'] for x in events if x['kind'] == 'submit')

    support = runpy.run_path(str(HERE / 'run_lifecycle.py'))
    out = HERE / ('parsed-save-' + uuid.uuid4().hex[:10])
    out.mkdir()
    yaml = support['yaml']
    cfg = yaml.safe_load((REPO / 'config.yml').read_text(encoding='utf-8-sig'))
    storage = REPO / (os.environ.get('TREE_STORAGE_PATH') or cfg['storage']['tree_fs_root'])
    run = support['Run'](out, storage, support['PREFIX'] + out.name)
    run.n = 1
    run.record('manifest', planned=1, source_trace=parse_dir, fixture=fixture, pdf_sha256=events[0]['sha256'])
    require, ok, sha = support['require'], support['ok'], support['sha']
    lock = HERE / '.lifecycle.lock'
    deadline = time.monotonic() + 240
    acquired = False
    try:
        while not acquired and time.monotonic() < deadline:
            try:
                fd = os.open(lock, os.O_EXCL | os.O_CREAT | os.O_WRONLY)
                os.close(fd)
                acquired = True
            except FileExistsError:
                time.sleep(1)
        require(acquired, 'lifecycle_lock_timeout')
        run.init()
        parsed = run.call('parse_task_status', task_id=task_id)
        payload = parsed.get('result', {})
        require(parsed.get('status') == 'done' and ok(payload), 'parse_task_unavailable')
        require(payload.get('source_filename') == fixture, 'unexpected_parse_source')
        path = Path(payload.get('markdown_path') or '')
        require(path.is_file() and path.suffix.lower() == '.md', 'verified_parse_path_missing')
        body = path.read_text(encoding='utf-8-sig')
        require(phrase in ' '.join(body.split()), 'parse_phrase_missing')
        run.record('parsed_content', sha256=sha(body), chars=len(body), expected_sentence_found=True)
        run.create('root')
        run.create('target', 'root')
        kb = run.kbs['target']['id']
        saved = run.call('kb_doc_save_parsed', parent_id=kb, markdown_path=str(path), source_filename=fixture,
                         description='Synthetic one-page archival parsing and save probe.')
        files = [run.item(x) for x in saved.get('files', [])]
        require(ok(saved) and saved.get('savedCount') == 1 and len(files) == 1 and files[0].get('id'), 'save_by_path_failed')
        d = files[0]
        run.settle(saved)
        idx = run.call('kb_index_document', kb_id=kb, doc_path=d['path'])
        stat = run.call('kb_search_stats', kb_id=kb)
        r = run.call('kb_search_vector', kb_id=kb, top_k=10, score_threshold=.01, slim=True,
                     query=phrase + ' Verification ' + uuid.uuid4().hex[:10])
        matches = [run.item(x) for x in r.get('results', []) if x.get('doc_path') == d['path'] and x.get('kb_id') == kb]
        page = run.pages('target')
        read = run.call('kb_doc_read', doc_id=d['id'])
        read_body = str(read.get('content', ''))
        checks = dict(index_ok=ok(idx), chunk_count=stat.get('stats', {}).get('chunk_count'),
                      vector_exact_path_and_kb=ok(r) and bool(matches),
                      uuid_in_shelf=(d['id'], d['path'], None) in page['actual'],
                      sentence_in_source=ok(read) and phrase in ' '.join(read_body.split()),
                      returned_content_matches_parse=sha(read_body) == sha(body))
        verdict = all(checks.values())
        run.record('outcome', checks=checks, completed=int(verdict), planned=1, exact_sentence=phrase,
                   doc=d, fixture_kb_id=kb)
        print(f'{out.name}: ' + ('verified' if verdict else 'verification_failed'))
        return int(not verdict)
    except support['StopTrial'] as exc:
        run.record('outcome', completed=0, planned=1, reason=str(exc))
        print(f'{out.name}: {exc}')
        return 1
    finally:
        if acquired:
            lock.unlink()


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--save-verified':
        raise SystemExit(save_probe(sys.argv[2]))
    if len(sys.argv) != 1:
        raise SystemExit('Usage: run_mineru_probe.py [--save-verified parse-<run>]')
    raise SystemExit(main())
