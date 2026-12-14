#!/usr/bin/env python3
"""Serial live MCP management experiment with fixture-only logs. Requires PyYAML.

Run with python -I -X utf8 run_lifecycle.py --confirm-live --trials 3, with
HMRS already healthy. Outputs a new run-* subdirectory; never reuses fixtures.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
REPO = next(p for p in HERE.parents if (p / 'scripts/mcp_call.py').is_file())
PREFIX = 'hmrs-20261211-life-'
SCOPES = ('source', 'target', 'root', 'global')
STAGES = ('empty', 'save_return', 'save_settled', 'save_explicit', 'rename_native',
          'rename_forced', 'move_native', 'move_forced', 'delete_native', 'delete_forced')
WRITES = ('hierarchy', 'controls', 'save', 'rename', 'move', 'delete')
TOPICS = ('amber ceramic dial with seven interlocking petals',
          'indigo accordion with thirteen pearlescent bellows',
          'copper sundial with nineteen triangular spokes')
MUTATIONS = ('kb_create', 'kb_doc_save_parsed', 'kb_index_document', 'kb_reindex',
             'kb_doc_update_meta', 'kb_doc_move', 'kb_doc_delete')


class StopTrial(Exception):
    pass


def require(value: Any, reason: str) -> None:
    if not value:
        raise StopTrial(reason)


def norm(x: Any) -> str:
    return str(x or '').replace('\\', '/')


def sha(x: str) -> str:
    return hashlib.sha256(x.strip().encode()).hexdigest()


def ok(x: dict) -> bool:
    return x.get('success') is True and not (x.get('timed_out') or x.get('timeout'))


def pick(data: Any, keys: str) -> dict:
    return {k: data[k] for k in keys.split() if k in data and isinstance(data[k], (str, int, float, bool, type(None)))} if isinstance(data, dict) else {}


def result(data: dict) -> dict:
    keys = ('success status count total page page_count page_size has_more savedCount failedCount '
            'indexed total_docs total_indexed total_failed total_skipped chunks chunk_count deleted '
            'deleted_chunks deleted_count failed skipped fresh stale orphan timed_out timeout')
    return {k: v for k, v in pick(data, keys).items() if not isinstance(v, str) or
            (k == 'status' and v in ('running', 'done', 'failed', 'error', 'pending'))} | {'has_error': bool(data.get('error'))}


class Run:
    def __init__(self, out: Path, storage: Path, prefix: str) -> None:
        self.out, self.storage, self.prefix = out, storage, prefix
        self.n = 0
        self.seq = 0
        self.kbs: dict[str, dict] = {}
        self.docs: dict[str, dict] = {}
        self.tasks: set[str] = set()

    def record(self, kind: str, **data: Any) -> None:
        with (self.out / 'raw.jsonl').open('a', encoding='utf-8') as f:
            stamp = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
            f.write(json.dumps(dict(kind=kind, trial=self.n, utc=stamp, **data)) + '\n')

    def owned(self, path: Any) -> bool:
        st = norm(path)
        return st.startswith(self.prefix + '-') and '..' not in st.split('/')

    def item(self, obj: Any) -> dict:
        if not isinstance(obj, dict):
            return {}
        p = norm(obj.get('path') or obj.get('doc_path'))
        if not self.owned(p):
            return {}
        return pick(obj, 'id file_id doc_id kb_id parentId parent_id name entry_type chunk_index score collection') | {'path': p}

    def clean(self, tool: str, r: dict) -> dict:
        z = result(r) | pick(r, 'task_id')
        if tool == 'kb_project_status':
            z.update(pick(r, 'ready app_mode'))
            z['services'] = {x: pick(r.get('services', {}).get(x), 'http_ok port available bolt_listening')
                             for x in ('backend', 'web', 'neo4j', 'mineru')}
        if tool == 'backend_status':
            z['health'] = pick(r.get('backend_health'), 'status')
            z['vector'] = pick(r.get('backend_health', {}).get('vector'), 'ready embedding_available')
            z['mineru'] = pick(r.get('mineru_status'), 'available running mode effective_mode')
        for k in ('catalog', 'results', 'files'):
            if isinstance(r.get(k), list):
                z[k] = [i for x in r[k] if (i := self.item(x))]
        for k in ('knowledgeBase', 'document'):
            if k in r:
                z[k] = self.item(r[k])
        if isinstance(r.get('stats'), dict):
            z['stats'] = pick(r['stats'], 'kb_id collection chunk_count')
        if isinstance(r.get('index_hygiene'), dict):
            h = r['index_hygiene']
            z['index_hygiene'] = {k: result(h[k]) for k in ('vectors', 'graph', 'reindexed') if isinstance(h.get(k), dict)}
            z['index_hygiene'].update({k: bool(h.get(k)) for k in ('cleanupError', 'reindexError', 'vectorsSkipped')})
        if isinstance(r.get('result'), dict):
            z['result'] = result(r['result']) | pick(r['result'], 'markdown_chars image_count parse_method')
        if isinstance(r.get('_auto_index'), dict):
            a = r['_auto_index']
            z['_auto_index'] = pick(a, 'triggered task_id') | {'documents': [pick(x, 'task_id') | self.item(x) for x in a.get('documents', [])]}
        if tool == 'kb_doc_read' and self.owned(r.get('path')):
            z.update(path=norm(r['path']), content_sha256=sha(str(r.get('content', ''))))
        return z

    def call(self, tool: str, **args: Any) -> dict:
        if tool in MUTATIONS:
            ks = {'kb_id', 'parent_id', 'target_kb_id'} & args.keys()
            ids = {v['id'] for v in self.kbs.values()}
            require(all(args[k] in ids for k in ks), 'outside_owned_fixture_kb')
            require(bool(ks) or tool == 'kb_create', 'unscoped_write')
            if tool == 'kb_create':
                require(self.owned(args['name']), 'unscoped_collection_name')
            if 'doc_path' in args:
                require(self.owned(args['doc_path']), 'unscoped_write_path')
        if tool == 'kb_task_status':
            require(args['task_id'] in self.tasks, 'unknown_local_task')
        self.seq += 1
        t0 = time.monotonic()
        failure = None
        try:
            p = subprocess.run([sys.executable, '-I', '-X', 'utf8', str(REPO / 'scripts/mcp_call.py'),
                                tool, json.dumps(args), '--raw'], cwd=REPO, capture_output=True,
                               encoding='utf-8', timeout=95, check=True)
            r = json.loads(p.stdout)
            if not isinstance(r, dict):
                raise TypeError('non-object response')
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            failure = type(exc).__name__
            r = {'success': False, 'error': True}
        saved = self.clean(tool, r)
        if failure:
            saved['transport_failure'] = failure
        logged = {k: v for k, v in args.items() if k not in ('markdown', 'file_path', 'markdown_path')}
        if 'markdown' in args:
            logged['markdown_sha256'] = sha(args['markdown'])
        self.record('mcp', seq=self.seq, tool=tool, args=logged, response=saved,
                    elapsed_ms=round((time.monotonic() - t0) * 1000, 1))
        return r

    def init(self) -> None:
        require(self.call('kb_project_status').get('ready') is True, 'project_not_ready')
        h = self.call('backend_status').get('backend_health', {})
        require(h.get('status') == 'healthy' and h.get('vector', {}).get('ready') is True, 'backend_not_ready')
        catalog = self.call('kb_list', lightweight=True)
        require(ok(catalog) and bool(catalog.get('catalog')), 'catalog_smoke_failed')
        require(not any(self.owned(x.get('path')) for x in catalog['catalog']), 'fixture_collision')
        require((self.storage / '.tree-fs.json').is_file(), 'tree_metadata_unavailable')

    def create(self, role: str, parent: str = '') -> None:
        name = f'{self.prefix}-{self.n:02d}-{role}'
        args = dict(name=name, description=f'Synthetic archival lifecycle fixture {role}.')
        if parent:
            args['parent_id'] = self.kbs[parent]['id']
        r = self.call('kb_create', **args)
        node = self.item(r.get('knowledgeBase'))
        require(ok(r) and node.get('id'), f'{role}_create_failed')
        self.kbs[role] = node

    def save(self, role: str, name: str, topic: str, marker: str) -> dict:
        body = (f'# {topic.capitalize()}\n\nSynthetic archival specimen {marker}. The registered object is an {topic}. '
                f'This fictional object is identified by the inventory code {marker}. Its label reads: {topic}.\n')
        r = self.call('kb_doc_save_parsed', parent_id=self.kbs[role]['id'], markdown=body,
                      source_filename=name + '.pdf', description=f'Synthetic lifecycle fixture for {topic}.', parse_method='auto')
        files = [self.item(x) for x in r.get('files', [])]
        require(ok(r) and r.get('savedCount') == 1 and len(files) == 1 and files[0].get('id'), f'{name}_save_failed')
        file = files[0]
        require(file['path'].rsplit('/', 1)[0] == self.kbs[role]['path'], 'save_wrong_parent')
        self.docs[name] = dict(id=file['id'], path=file['path'], role=role, sha=sha(body))
        return r

    def task(self, task_id: str) -> bool:
        self.tasks.add(task_id)
        deadline = time.monotonic() + 65
        while time.monotonic() < deadline:
            r = self.call('kb_task_status', task_id=task_id)
            if r.get('status') == 'done':
                return r.get('result', {}).get('success', True) is True
            if not ok(r) or r.get('status') in ('failed', 'error'):
                return False
            time.sleep(.4)
        return False

    def settle(self, save: dict) -> None:
        a = save.get('_auto_index', {})
        ids = [x['task_id'] for x in a.get('documents', []) if x.get('task_id')]
        verdicts = [self.task(x) for x in ids]
        self.record('save_auto_tasks', advertised=len(ids), completed=sum(verdicts), checked=len(verdicts))

    def pages(self, role: str) -> dict:
        kb = self.kbs[role]['id']
        pages, items = [], []
        for page in range(1, 9):
            r = self.call('kb_get_documents', kb_id=kb, lightweight=True, page=page, page_size=1)
            pages.append(r)
            items += r.get('catalog', [])
            if not ok(r) or not r.get('has_more'):
                break
        actual = [(x.get('doc_id'), norm(x.get('doc_path')), x.get('entry_type')) for x in items if self.owned(x.get('doc_path'))]
        beyond = self.call('kb_get_documents', kb_id=kb, lightweight=True, page=len(pages) + 1, page_size=1)
        counts_ok = all(ok(p) and p.get('total') == len(items) and p.get('page') == i
                        and p.get('page_size') == 1 and p.get('page_count') == max(1, len(items))
                        and p.get('count') == len(p.get('catalog', [])) and p.get('has_more') is (i < len(pages))
                        for i, p in enumerate(pages, 1))
        clamp = (ok(beyond) and all(beyond.get(k) == pages[-1].get(k) for k in
                 ('page', 'count', 'catalog', 'has_more', 'total')) and beyond.get('has_more') is False)
        return dict(actual=actual, counts_ok=counts_ok, pages_returned=len(pages),
                    clamp_ok=clamp, beyond_count=beyond.get('count'),
                    beyond_empty=ok(beyond) and beyond.get('count') == 0)

    def storage_check(self, aliases: list[str], retired: str | None) -> dict:
        d = self.docs.get('focal')
        expected = [(d['id'], d['path'])] if d else []
        fid = d['id'] if d else retired
        try:
            tree = json.loads((self.storage / '.tree-fs.json').read_text(encoding='utf-8-sig'))
            def match(item: dict) -> bool:
                return norm(item.get('path')) in aliases or (bool(fid) and item.get('id') == fid)
            tree_found = [(x.get('id'), norm(x.get('path'))) for x in tree['files'] if match(x)]
            y_found = []
            for kb in self.kbs.values():
                yp = self.storage / kb['path'] / '.knowledge-base.yml'
                if yp.is_file():
                    y = yaml.safe_load(yp.read_text(encoding='utf-8-sig')) or {}
                    for x in y.get('documents', []):
                        if match(x):
                            vector_meta = x.get('vector_index') or (x.get('metadata') or {}).get('vector_index')
                            y_found.append((kb['id'], x.get('id'), norm(x.get('path')), bool(vector_meta)))
            disk_found = [(p, sha((self.storage / p).read_text(encoding='utf-8-sig'))) for p in sorted(set(aliases))
                          if (self.storage / p).is_file()]
            y_expected = [(self.kbs[d['role']]['id'], d['id'], d['path'])] if d else []
            return dict(disk=disk_found, tree=tree_found, yaml=y_found,
                        disk_ok=disk_found == ([(d['path'], d['sha'])] if d else []),
                        tree_ok=tree_found == expected, yaml_ok=[x[:3] for x in y_found] == y_expected)
        except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as e:
            return dict(disk_ok=False, tree_ok=False, yaml_ok=False, error_class=type(e).__name__)

    def checkpoint(self, stage: str, topic: str, marker: str, aliases: list[str], retired: str | None = None) -> None:
        d = self.docs.get('focal')
        vector = {}
        for scope in SCOPES:
            nonce = uuid.uuid5(uuid.NAMESPACE_OID, f'{marker}:{stage}:{scope}').hex[:10]
            expected = (d['path'], self.kbs[d['role']]['id']) if d and scope in (d['role'], 'root', 'global') else None
            r = self.call('kb_search_vector', query=f'{topic}. Inventory code {marker}. Probe {nonce}.',
                          kb_id=self.kbs[scope]['id'] if scope != 'global' else '', top_k=10,
                          score_threshold=.01, slim=True, wait_budget_ms=10000)
            found = [(norm(x.get('doc_path')), x.get('kb_id')) for x in r.get('results', [])
                     if norm(x.get('doc_path')) in aliases]
            observed = set(found)
            usable = ok(r) and isinstance(r.get('results'), list)
            vector[scope] = dict(expected=expected, observed=sorted(observed, key=str), usable=usable,
                                 unexpected_hits=sum(x != expected for x in found),
                                 verdict=usable and observed == ({expected} if expected else set()))
        xyz = self.storage_check(aliases, retired)
        exact_read = None
        if d or retired:
            read = self.call('kb_doc_read', doc_id=d['id'] if d else retired, max_chars=4000)
            exact_read = (ok(read) and norm(read.get('path')) == d['path'] and sha(str(read.get('content', ''))) == d['sha']) if d else (
                          not ok(read) and (read.get('status') == 404 or 'not found' in str(read.get('error', '')).lower()))
        pages, stats = {}, {}
        for scope in ('source', 'target', 'root'):
            p = self.pages(scope)
            expected = ([(None, self.kbs[s]['path'], 'sub_kb') for s in ('source', 'target')] if scope == 'root' else
                        [(x['id'], x['path'], None) for x in self.docs.values() if x['role'] == scope])
            p['exact_set'] = set(p['actual']) == set(expected) and len(p['actual']) == len(expected)
            p['expected'] = expected
            pages[scope] = p
            r = self.call('kb_search_stats', kb_id=self.kbs[scope]['id'])
            stats[scope] = {'ok': ok(r)} | pick(r.get('stats'), 'collection chunk_count')
        self.record('checkpoint', stage=stage, focal=d, retired=retired, storage=xyz, exact_read=exact_read,
                    pagination=pages, stats=stats, vector=vector)
        print(f'trial {self.n} {stage}: storage={xyz["disk_ok"], xyz["tree_ok"], xyz["yaml_ok"]} '
              f'vector={[x["verdict"] for x in vector.values()]} pages={[x["exact_set"] for x in pages.values()]}', flush=True)

    def preview(self, stage: str, path: str | None = None) -> None:
        d = self.docs['focal']
        p = self.pages(d['role'])
        match = (d['id'], d['path'], None) in p['actual']
        safe = match and p['counts_ok'] and self.owned(d['path'])
        if path:
            safe = safe and self.owned(path) and not (self.storage / path).exists()
        self.record('dry_run', stage=stage, focal=d, destination=path, exact_uuid=match, safe=safe)
        require(safe, f'{stage}_scope_preview_failed')

    def reindex(self, stage: str, *scopes: str) -> None:
        for role in scopes:
            kid = self.kbs[role]['id']
            self.record('dry_run', stage=stage, role=role, kb_id=kid)
            r = self.call('kb_reindex', kb_id=kid, force=True)
            self.record('reindex', stage=stage, scope=role, ok=bool(r.get('task_id') and self.task(r['task_id'])))

    def operation(self, stage: str, passed: bool) -> None:
        self.record('write', stage=stage, ok=passed)
        require(passed, stage + '_failed')

    def trial(self, n: int) -> None:
        self.n, self.kbs, self.docs, self.tasks = n, {}, {}, set()
        topic = TOPICS[(n - 1) % len(TOPICS)]
        marker = f'{self.prefix} specimen {n:02d}'
        self.record('trial_start', topic=topic, marker=marker)
        self.create('root')
        self.create('source', 'root')
        self.create('target', 'root')
        top = self.call('kb_list', lightweight=True, parent_id='__root__')
        child = self.call('kb_list', lightweight=True, parent_id=self.kbs['root']['id'])
        self.operation('hierarchy', ok(top) and ok(child) and any(x['kb_id'] == self.kbs['root']['id'] for x in top['catalog'])
                       and {x['kb_id'] for x in child['catalog']} == {self.kbs[s]['id'] for s in ('source', 'target')})
        for role, phrase in [('source', 'green paper engineering notebook'), ('target', 'violet silk cabinet liner')]:
            name = role + '-pagination-control'
            self.settle(self.save(role, name, phrase, f'neutral {role}'))
            r = self.call('kb_index_document', kb_id=self.kbs[role]['id'], doc_path=self.docs[name]['path'])
            require(ok(r), 'control_index_failed')
        self.operation('controls', True)
        source, target = self.kbs['source'], self.kbs['target']
        aliases = [source['path'] + '/focal.md', source['path'] + '/focal-renamed.md', target['path'] + '/focal-renamed.md']
        self.checkpoint('empty', topic, marker, aliases)
        save = self.save('source', 'focal', topic, marker)
        d = self.docs['focal']
        self.operation('save', d['path'] == aliases[0])
        self.checkpoint('save_return', topic, marker, aliases)
        self.settle(save)
        self.checkpoint('save_settled', topic, marker, aliases)
        r = self.call('kb_index_document', kb_id=source['id'], doc_path=d['path'])
        self.record('reindex', stage='save_explicit', scope='source', ok=ok(r))
        self.checkpoint('save_explicit', topic, marker, aliases)
        require(ok(r), 'save_explicit_index_failed')
        self.preview('rename', aliases[1])
        r = self.call('kb_doc_update_meta', kb_id=source['id'], doc_path=d['path'], name='focal-renamed.md')
        node = self.item(r.get('document'))
        self.operation('rename', ok(r) and node.get('id') == d['id'] and node.get('path') == aliases[1])
        d['path'] = aliases[1]
        self.checkpoint('rename_native', topic, marker, aliases)
        self.reindex('rename_forced', 'source')
        self.checkpoint('rename_forced', topic, marker, aliases)
        self.preview('move', aliases[2])
        r = self.call('kb_doc_move', doc_path=d['path'], target_kb_id=target['id'])
        node = self.item(r.get('document'))
        self.operation('move', ok(r) and node.get('id') == d['id'] and node.get('path') == aliases[2])
        d.update(path=aliases[2], role='target')
        self.checkpoint('move_native', topic, marker, aliases)
        r = self.call('kb_index_document', kb_id=target['id'], doc_path=d['path'])
        self.record('reindex', stage='move_single', scope='target', ok=ok(r))
        self.reindex('move_forced', 'source', 'target')
        self.checkpoint('move_forced', topic, marker, aliases)
        for role in ('source', 'target'):
            self.call('experience_check_stale', kb_id=self.kbs[role]['id'])
        self.preview('delete')
        r = self.call('kb_doc_delete', kb_id=target['id'], doc_path=d['path'])
        self.operation('delete', ok(r))
        del self.docs['focal']
        self.checkpoint('delete_native', topic, marker, aliases, d['id'])
        self.reindex('delete_forced', 'target')
        self.checkpoint('delete_forced', topic, marker, aliases, d['id'])
        self.call('experience_check_stale', kb_id=target['id'])


def summarize(out: Path, planned: int) -> None:
    rows = [json.loads(line) for line in (out / 'raw.jsonl').read_text(encoding='utf-8').splitlines()]
    metrics = []

    def push(stage: str, measure: str, values: list[bool]) -> None:
        metrics.append(dict(stage=stage, measure=measure, planned=planned, observed=len(values),
                            passed=sum(values), failed=len(values) - sum(values), not_observed=planned - len(values)))

    for stage in WRITES:
        push(stage, 'write_receipt_and_exact_identity', [r['ok'] for r in rows if r['kind'] == 'write' and r['stage'] == stage])
    for stage in STAGES:
        xs = [r for r in rows if r['kind'] == 'checkpoint' and r['stage'] == stage]
        for key in ('disk_ok', 'tree_ok', 'yaml_ok'):
            push(stage, key, [r['storage'][key] for r in xs])
        if stage != 'empty':
            push(stage, 'exact_uuid_read_or_404', [bool(r['exact_read']) for r in xs])
        for scope in ('source', 'target', 'root'):
            push(stage, 'pagination_' + scope, [all(r['pagination'][scope][k] for k in ('counts_ok', 'exact_set', 'clamp_ok')) for r in xs])
            push(stage, 'stats_' + scope + '_available', [r['stats'][scope]['ok'] and 'chunk_count' in r['stats'][scope] for r in xs])
        for scope in SCOPES:
            push(stage, 'vector_' + scope + '_path_and_kb_uuid', [r['vector'][scope]['verdict'] for r in xs])
    with (out / 'summary.csv').open('w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(metrics[0]))
        w.writeheader()
        w.writerows(metrics)


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--confirm-live', action='store_true', help='allow fixture-only writes and focal deletion')
    cli.add_argument('--trials', type=int, choices=range(1, 9), default=3)
    cli.add_argument('--storage', type=Path, help='read-only override of the tree storage root')
    args = cli.parse_args()
    if not args.confirm_live:
        cli.error('--confirm-live is required')
    cfg = yaml.safe_load((REPO / 'config.yml').read_text(encoding='utf-8-sig'))
    storage = (REPO / (args.storage or Path(os.environ.get('TREE_STORAGE_PATH') or cfg['storage']['tree_fs_root']))).resolve()
    run_id = uuid.uuid4().hex[:10]
    out = HERE / ('run-' + run_id)
    lock = HERE / '.lifecycle.lock'
    fd = os.open(lock, os.O_EXCL | os.O_CREAT | os.O_WRONLY)
    try:
        os.close(fd)
        out.mkdir()
        run = Run(out, storage, PREFIX + run_id)
        commit = subprocess.check_output(['git', '-C', str(REPO), 'rev-parse', 'HEAD'], text=True).strip()
        run.record('manifest', run_id=run_id, planned=args.trials, prefix=run.prefix, commit=commit,
                   transport='repository MCP CLI (SSE)', page_size=1, protocol_version=1)
        print(f'{out.name}: {args.trials} planned trials', flush=True)
        complete = 0
        try:
            run.init()
            for i in range(1, args.trials + 1):
                try:
                    run.trial(i)
                    complete += 1
                    run.record('trial_end', complete=True)
                except StopTrial as e:
                    run.record('trial_end', complete=False, stop_reason=str(e))
                    print(f'trial {i} stopped at {e}', flush=True)
        except StopTrial as e:
            run.record('preflight_blocked', reason=str(e))
        finally:
            summarize(out, args.trials)
        return int(complete != args.trials)
    finally:
        lock.unlink()


if __name__ == '__main__':
    raise SystemExit(main())
