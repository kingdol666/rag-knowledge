"""Run the paired synthetic HMRS experiment through MCP and OMP."""
import asyncio
import hashlib
import json
import os
import random
import re
import shutil
import sys
import time
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession
from mcp.client.sse import sse_client

HERE = Path(__file__).resolve().parent
MODEL = 'ustc/qwen-flash'
SCORE_FLOOR = 0.01
READ_LIMIT = 3
READ_CHARS = 1800
PACK_CHARS = 2600
ARMS = ('hierarchical', 'faceted', 'global', 'no_shelf', 'gate_rank', 'ungated_short', 'gate_short')


def load(name):
    return json.loads((HERE / name).read_text(encoding='utf-8'))


def save(name, result):
    target = HERE / name
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(target)


def sha(name):
    return hashlib.sha256((HERE / name).read_bytes()).hexdigest()


def normalize_path(value):
    return str(value or '').replace('\\', '/').casefold()


class Experiment:
    def __init__(self, session, scratch):
        self.session = session
        self.scratch = scratch
        self.omp = shutil.which('omp.exe') or shutil.which('omp')
        if not self.omp:
            raise RuntimeError('OMP executable not found')
        self.fixture = load('fixture.json')
        self.ingestion = load('ingestion.json')
        self.parents = self.ingestion['parents']
        self.collections = self.ingestion['collections']
        self.documents = self.ingestion['documents']
        self.question_ids = {question['id'] for question in self.fixture['questions']}
        if self.ingestion['fixture_sha256'] != sha('fixture.json'):
            raise RuntimeError('The ingestion ledger does not match the frozen fixture')
        if set(self.documents) != {d['id'] for d in self.fixture['documents']}:
            raise RuntimeError('The live snapshot is missing one or more fixture documents')
        self.path_ids = {normalize_path(d['path']): k for k, d in self.documents.items()}
        self.live_ids = {d['id']: k for k, d in self.documents.items()}
        self.catalog = {}
        self.shelves = {}
        self.tally = {}
        self.limit = asyncio.Semaphore(4)
        self.model_limit = asyncio.Semaphore(2)
        self.queries = {}
        self.batch_log = []

    async def call(self, name, check=True, **arguments):
        async with self.limit:
            response = await self.session.call_tool(name, arguments)
        if response.isError or not response.content:
            raise RuntimeError(f'{name} returned an MCP error')
        data = json.loads(response.content[0].text)
        if check and data.get('success') is False:
            raise RuntimeError(f'{name}: {data.get("error", "unsuccessful")}')
        return data

    async def model(self, instruction, cases, label):
        prompt = (instruction + '\nProcess each item independently. End with a single JSON '
                  'object keyed by the item IDs. Do not combine information across items.\n'
                  + json.dumps(cases, ensure_ascii=False, separators=(',', ':')))
        async with self.model_limit:
            for attempt in range(3):
                started = time.perf_counter()
                process = await asyncio.create_subprocess_exec(
                    self.omp, '--model=' + MODEL, '--thinking=off', '--no-tools', '--no-skills',
                    '--no-context-files', '--no-extensions', '--no-session', '--mode=json',
                    '--system-prompt=You are a benchmark participant. Do not use tools. Follow the user data task and end with the requested JSON object.',
                    '--max-time=75s', '-p', prompt, cwd=self.scratch, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                try:
                    stdout, _ = await asyncio.wait_for(process.communicate(), 110)
                except TimeoutError:
                    process.kill()
                    await process.wait()
                    stdout = b''
                events = []
                for line in stdout.decode('utf-8', 'replace').splitlines():
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        continue
                messages = [e['message'] for e in events if e.get('type') == 'message_end'
                            and e.get('message', {}).get('role') == 'assistant']
                message = messages[-1] if messages else {}
                provider, model = message.get('provider'), message.get('model')
                text = ''.join(part.get('text', '') for part in message.get('content', [])
                               if part.get('type') == 'text')
                error = message.get('errorMessage', '')
                data = None
                if process.returncode == 0 and (provider, model) == ('ustc', 'qwen-flash'):
                    for match in re.finditer(r'\{', text):
                        try:
                            candidate, _ = json.JSONDecoder().raw_decode(text[match.start():])
                            if isinstance(candidate, dict) and set(candidate) == set(cases):
                                data = candidate
                        except ValueError:
                            continue
                self.batch_log.append({'stage': label, 'ids': list(cases), 'attempt': attempt + 1,
                                       'seconds': time.perf_counter() - started, 'provider': provider,
                                       'model': model, 'stop_reason': message.get('stopReason'),
                                       'success': data is not None, 'usage': message.get('usage'),
                                       'prompt_chars': len(prompt),
                                       'error_type': ('rate limit' if '429' in error else
                                                      'provider error' if error else
                                                      'missing output' if not text else
                                                      'invalid object' if data is None else None)})
                if data is not None:
                    return data
                if attempt < 2:
                    await asyncio.sleep(5 * (attempt + 1))
        # Retry only the cases without a usable batch. Preserve these attempts in the log.
        if len(cases) > 1:
            out = {}
            for key, value in cases.items():
                out.update(await self.model(instruction, {key: value}, label))
            return out
        return dict.fromkeys(cases)

    async def batches(self, instruction, cases, label, size=5):
        if not cases:
            return {}
        entries = list(cases.items())
        chunks = [dict(entries[i:i + size]) for i in range(0, len(entries), size)]
        result = await asyncio.gather(*(self.model(instruction, chunk, label) for chunk in chunks))
        return {key: value for chunk in result for key, value in chunk.items()}

    async def catalog_cards(self):
        root = self.ingestion['root']
        root_id = root if isinstance(root, str) else root['id']
        reverse = {v: k for k, v in (self.parents | self.collections).items()}
        for parent_id in [root_id, *self.parents.values()]:
            result = await self.call('kb_list', lightweight=True, parent_id=parent_id)
            for row in result['catalog']:
                live_id = row['kb_id']
                if live_id in reverse:
                    self.catalog[reverse[live_id]] = {
                        'id': reverse[live_id], 'name': row['name'], 'description': row['description'],
                        'parent': reverse.get(parent_id)}
        if set(self.catalog) != set(reverse.values()):
            raise RuntimeError('Live catalogue did not expose the expected hierarchy')
        for key, live_id in self.collections.items():
            rows = []
            page = 1
            while True:
                result = await self.call('kb_get_documents', kb_id=live_id, lightweight=True,
                                         page=page, page_size=12)
                rows.extend(result['catalog'])
                if not result.get('has_more'):
                    break
                page += 1
            self.shelves[key] = [dict(id=self.live_ids.get(row.get('doc_id')) or
                                      self.path_ids.get(normalize_path(row.get('doc_path'))),
                                      title=row['name'], description=row['description'])
                                 for row in rows]
            if any(row['id'] is None for row in self.shelves[key]):
                raise RuntimeError('Unexpected document on a fixture shelf')
            self.tally[key] = page
        if {row['id'] for rows in self.shelves.values() for row in rows} != set(self.documents):
            raise RuntimeError('Live shelves did not expose the complete fixture')
        save('metadata_snapshot.json', {'catalog': self.catalog, 'shelves': self.shelves,
                                        'shelf_calls': self.tally})

    async def routes(self):
        cases = {q['id']: {'question': q['query']} for q in self.fixture['questions']
                 if not q.get('requested_collections')}
        parent_cards = [self.catalog[p] for p in self.parents]
        instruction = ('Select the collections you would search for each question. Return '
                       'an array of valid collection IDs as each value, best first. '
                       'Keep every plausible collection needed to answer multi-part '
                       'questions. Pick at least one if unsure. ')
        parents = await self.batches(instruction + 'Choose at most two top-level IDs.',
                                     {k: v | {'options': parent_cards} for k, v in cases.items()}, 'parent')
        leaf_groups = {k: [self.catalog[leaf] for leaf in self.collections
                           if self.catalog[leaf]['parent'] in self.valid_ids(parents[k], self.parents, 2)]
                       for k in cases}
        leaf_choice = await self.batches(instruction + 'Choose at most three leaf IDs.',
                                         {k: v | {'options': leaf_groups[k]} for k, v in cases.items()}, 'leaf')
        equivalent_cards = [self.catalog[leaf] | {'parent_card': self.catalog[self.catalog[leaf]['parent']]}
                            for leaf in self.collections]
        flat = await self.batches(instruction + 'Choose at most three leaf IDs from the flat facets.',
                                  {k: v | {'options': equivalent_cards} for k, v in cases.items()}, 'facet')
        routes = {}
        for q in self.fixture['questions']:
            key = q['id']
            requested = q.get('requested_collections')
            allowed = [c for c in (requested or self.collections) if c not in q.get('denied_collections', [])]
            if requested:
                hierarchy, faceted, visits = allowed, allowed, []
            else:
                visits = self.valid_ids(parents[key], self.parents, 2)
                hierarchy = self.valid_ids(leaf_choice[key], [v['id'] for v in leaf_groups[key]], 3)
                faceted = self.valid_ids(flat[key], allowed, 3)
            routes[key] = {'hierarchical': hierarchy, 'faceted': faceted, 'global': allowed,
                           'parents': visits, 'allowed': allowed}
        save('routes.json', routes)
        return routes

    @staticmethod
    def valid_ids(value, allowed, limit):
        if not isinstance(value, list):
            return []
        return list(dict.fromkeys(v for v in value if isinstance(v, str) and v in allowed))[:limit]

    async def search(self, q, leaf):
        attempts = []
        for attempt in range(2):
            started = time.perf_counter()
            reply = await self.call('kb_search_vector', kb_id=self.collections[leaf], query=q['query'],
                                    top_k=8, score_threshold=SCORE_FLOOR, slim=True,
                                    wait_budget_ms=35000)
            retrieval = reply.get('retrieval', {})
            attempts.append({'retrieval': retrieval, 'seconds': time.perf_counter() - started,
                             'chunks': len(reply.get('results', [])),
                             'skipped_collections': reply.get('skipped_collections')})
            if (retrieval.get('status') == 'completed' and not retrieval.get('degraded')
                    and not reply.get('degraded') and not reply.get('timed_out')
                    and not reply.get('skipped_collections')):
                break
            if attempt == 0:
                await asyncio.sleep(1)
        else:
            return {'error': 'Vector search did not complete', 'attempts': attempts}
        hits = {}
        for row in reply.get('results', []):
            doc = self.path_ids.get(normalize_path(row.get('doc_path'))) or self.live_ids.get(row.get('doc_id'))
            if doc is None or self.documents[doc]['collection'] != leaf:
                raise RuntimeError('Scoped vector search returned a document outside its fixture leaf')
            hits[doc] = max(hits.get(doc, 0), float(row.get('score') or 0))
        return {'hits': hits, 'attempts': attempts}

    async def unit(self, q, routes):
        search = {}
        for leaf in routes['allowed']:
            try:
                search[leaf] = await self.search(q, leaf)
            except Exception as error:
                search[leaf] = {'error': str(error)}
        return search

    @staticmethod
    def ranked(scope, source):
        return sorted(((doc, score) for c in scope for doc, score in source[c].get('hits', {}).items()),
                      key=lambda row: (-row[1], row[0]))[:8]

    async def read(self, doc):
        info = self.documents[doc]
        reply = await self.call('kb_doc_read', doc_id=info['id'], max_chars=READ_CHARS)
        text = reply.get('content')
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError('No source content returned')
        if reply.get('truncated') or reply.get('has_more'):
            raise RuntimeError('Source exceeded the read budget')
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        if normalize_path(reply.get('path')) != normalize_path(info['path']) or digest != info['body_sha256']:
            raise RuntimeError('Source identity or content differs from the frozen fixture')
        return {'doc': doc, 'text': text, 'path': info['path'], 'sha256': digest}

    async def gate(self, query, sources):
        if not sources:
            return {'real_engine': None, 'candidate_count': 0, 'scored_count': 0, 'survivors': []}
        inputs = [dict(doc_path=self.documents[x['doc']]['path'], content=x['text']) for x in sources]
        data = await self.call('kb_laya_judge', query=query, documents=json.dumps(inputs), criterion='evidence',
                               threshold=0.5, max_evidence_chars=8000, include_text=True)
        summary = data.get('jev', data)
        if summary.get('real_engine') is not True or summary.get('status') != 'ok':
            raise RuntimeError('Laya failed to score all supplied passages')
        spans = []
        for row in data.get('result_list', data.get('survivors', [])):
            doc = self.path_ids[normalize_path(row['doc_path'])]
            spans.append({'doc': doc, 'text': row['text'], 'score': row['score']})
        order = {x['doc']: i for i, x in enumerate(sources)}
        spans.sort(key=lambda x: order[x['doc']])
        return {k: summary.get(k, data.get(k)) for k in ('real_engine', 'candidate_count', 'scored_count', 'scores')} | {
            'survivors': spans}

    @staticmethod
    def pack(spans, short):
        if short:
            spans = sorted(spans, key=lambda x: len(x['text']))
        result = []
        left = PACK_CHARS
        for span in spans:
            if left <= 0:
                break
            text = span['text'][:left]
            result.append({'doc': span['doc'], 'text': text})
            left -= len(text)
        return result

    async def retrieve(self, routes):
        questions = self.fixture['questions']
        searches = {}
        for q in questions:
            searches[q['id']] = await self.unit(q, routes[q['id']])
            save('searches.json', searches)
        print('Completed all planned scoped vector checks', flush=True)
        stages = {}
        for arm in ARMS[:3]:
            cases = {}
            stages[arm] = {}
            for q in questions:
                qid = q['id']
                scope = routes[qid][arm]
                candidates = self.ranked(scope, searches[qid])
                cards = {card['id']: card for leaf in scope for card in self.shelves[leaf]}
                if candidates:
                    cases[qid] = {'question': q['query'],
                                  'documents': [cards[doc] for doc, _ in candidates]}
                stages[arm][qid] = {'rank': candidates, 'scope': scope}
            picked = await self.batches(
                'Each document list is in descending dense rank. Use the question and each '
                'document title and description to choose up to three documents to open. '
                'Return a JSON array of document IDs in read priority for each item. If '
                'you cannot decide, take the first three. Do not answer the question.', cases, 'shelf_' + arm)
            for qid, value in stages[arm].items():
                valid = [doc for doc, _ in value['rank']]
                value['picks'] = self.valid_ids(picked.get(qid), valid, READ_LIMIT)
                value['model_error'] = bool(valid and not value['picks'])
        stages['no_shelf'] = {qid: value | {'picks': [doc for doc, _ in value['rank']][:READ_LIMIT],
                                          'model_error': False}
                              for qid, value in stages['hierarchical'].items()}
        save('candidates.json', stages)
        sources = {}
        gates = {}
        for q in questions:
            qid = q['id']
            picks = {doc for a in stages for doc in stages[a][qid]['picks']}
            ids = sorted(picks)
            results = await asyncio.gather(*(self.read(doc) for doc in ids), return_exceptions=True)
            sources[qid] = {doc: {'error': str(item)} if isinstance(item, Exception) else item
                            for doc, item in zip(ids, results)}
        save('source_reads.json', sources)
        # Serial gate scoring prevents multiple resident GPU jobs from competing.
        for q in questions:
            qid = q['id']
            pool = [sources[qid][doc] for doc in stages['hierarchical'][qid]['picks']
                    if 'error' not in sources[qid][doc]]
            try:
                gates[qid] = await self.gate(q['query'], pool)
            except Exception as error:
                gates[qid] = {'error': str(error), 'survivors': []}
            save('gate_traces.json', gates)
        return searches, stages, sources, gates

    async def answer(self, routes, searches, stages, sources, gates, resume):
        arms_done = load('trials.json')['trials'] if resume and (HERE / 'trials.json').exists() else []
        questions = self.fixture['questions']
        for arm in ARMS:
            if sum(r['arm'] == arm for r in arms_done) == len(questions):
                continue
            source_arm = arm if arm in stages else 'hierarchical'
            trials = {}
            cases = {}
            for q in questions:
                qid = q['id']
                pick = stages[source_arm][qid]
                source = [sources[qid][doc] for doc in pick['picks'] if 'error' not in sources[qid][doc]]
                use_gate = arm in ('gate_rank', 'gate_short')
                pool = gates[qid]['survivors'] if use_gate else source
                evidence = self.pack(pool, arm in ('ungated_short', 'gate_short'))
                denied = q.get('denied_collections', [])
                errors = [searches[qid][c]['error'] for c in pick['scope'] if 'error' in searches[qid][c]]
                errors += [sources[qid][doc]['error'] for doc in pick['picks'] if 'error' in sources[qid][doc]]
                if use_gate and gates[qid].get('error'):
                    errors.append(gates[qid]['error'])
                if pick['model_error'] or (not pick['scope'] and not q.get('requested_collections')):
                    errors.append('No usable routing or shelf selection')
                catalogs = 0 if q.get('requested_collections') else (
                    1 + len(routes[qid]['parents']) if source_arm in ('hierarchical', 'no_shelf') else
                    1 if source_arm == 'faceted' else 0)
                calls = (catalogs + len(pick['scope']) + len(pick['picks']) +
                         (sum(self.tally[c] for c in pick['scope']) if source_arm != 'no_shelf' else 0) +
                         int(use_gate and bool(source)))
                trials[qid] = {'arm': arm, 'question_id': qid, 'question_class': q['question_class'],
                               'expected': q['expected'],
                               'allowed_scope': [d['id'] for d in self.fixture['documents']
                                                 if d['collection'] in routes[qid]['allowed']],
                               'expected_status': 'complete' if q['expected_status'] == 'answered' else q['expected_status'],
                               'selected_collections': pick['scope'], 'denied_collections': denied,
                               'read_sources': source, 'evidence': evidence, 'errors': errors,
                               'metrics': {'logical_tool_calls': calls,
                                           'seen_source_bytes': sum(len(x['text'].encode('utf-8')) for x in source),
                                           'total_source_chars': sum(len(x['text']) for x in source),
                                           'returned_evidence_chars': sum(len(x['text']) for x in evidence)}}
                if not errors:
                    cases[qid] = {'question': q['query'], 'restricted': bool(denied), 'passages': evidence}
            answers = await self.batches(
                'Quote the supplied sources to answer each question as precisely as possible. '
                'Use only these passages. Return per item {"status":"complete|partial|not_found",'
                '"claims":[{"doc":"document ID","quote":"exact sentence from that document"}]}. '
                'For every requested fact that is available, choose the single whole sentence '
                'that most directly answers it. Prefer the current revision named or implied by the '
                'question. Use partial if restricted is true and give the available facts. For '
                'unrestricted questions use complete if any requested fact is supported, otherwise '
                'not_found and an empty claims list. Do not infer or add explanations.', cases, 'answer_' + arm, 4)
            for qid, trial in trials.items():
                answer = answers.get(qid)
                valid = (isinstance(answer, dict) and answer.get('status') in ('complete', 'partial', 'not_found')
                         and isinstance(answer.get('claims'), list) and all(
                            isinstance(x, dict) and all(isinstance(x.get(k), str) and x[k]
                                                        for k in ('doc', 'quote')) for x in answer['claims']))
                if not valid:
                    if not trial['errors']:
                        trial['errors'].append('OMP did not return a valid answer object')
                    answer = {'status': 'error', 'claims': []}
                trial['status'] = answer['status']
                trial['answer'] = answer
            arms_done.extend(trials.values())
            save('trials.json', {'model': MODEL, 'fixture_sha256': sha('fixture.json'), 'trials': arms_done})
            save('model_calls.json', self.batch_log)
            print(f'{arm}: completed {len(trials)} rows', flush=True)


async def main():
    resume = '--resume' in sys.argv
    os.environ.setdefault('NO_PROXY', '127.0.0.1,localhost')
    with TemporaryDirectory(prefix='hmrs-omp-') as scratch:
        async with sse_client('http://127.0.0.1:8000/sse', sse_read_timeout=900) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=150)) as session:
                await session.initialize()
                runner = Experiment(session, scratch)
                await runner.catalog_cards()
                if resume and all((HERE / name).exists() for name in ('routes.json', 'searches.json', 'candidates.json', 'source_reads.json', 'gate_traces.json')):
                    routes = load('routes.json')
                    artifacts = [load(name) for name in ('searches.json', 'candidates.json', 'source_reads.json', 'gate_traces.json')]
                    if set(artifacts[-1]) != runner.question_ids:
                        raise RuntimeError('Gate checkpoint does not cover all questions')
                    runner.batch_log = load('model_calls.json') if (HERE / 'model_calls.json').exists() else []
                else:
                    if resume and (HERE / 'routes.json').exists():
                        routes = load('routes.json')
                        runner.batch_log = load('model_calls.json') if (HERE / 'model_calls.json').exists() else []
                    else:
                        routes = await runner.routes()
                        save('model_calls.json', runner.batch_log)
                    print('Catalogue and facet decisions recorded', flush=True)
                    for _ in range(45):
                        if load('ingestion.json')['status'] == 'ready':
                            break
                        await asyncio.sleep(5)
                    else:
                        raise RuntimeError('Ingestion did not verify all vector-index receipts')
                    artifacts = await runner.retrieve(routes)
                    save('model_calls.json', runner.batch_log)
                    print('Vector results, source reads and gate traces recorded', flush=True)
                await runner.answer(routes, *artifacts, resume=resume)


if __name__ == '__main__':
    asyncio.run(main())
