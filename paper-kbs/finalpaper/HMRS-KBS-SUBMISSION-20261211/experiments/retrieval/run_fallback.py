"""E9: catalogue-first retrieval with answer-conditioned scope verification.

Pass 1 is the recorded catalogue-first arm, reused unchanged so that the only
difference between the two arms is the verification step. For an unrestricted
question whose first-pass status is not ``complete``, the policy expands the
search scope to the union of the catalogue-selected and facet-selected leaves,
selects documents again, reads them and answers again. Restricted questions are
never expanded because the access mask is known to the client.

Run ``python run_fallback.py``. It writes trials-fallback.json,
fallback-trace.json and model_calls_fallback.json next to the recorded run.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import timedelta
from tempfile import TemporaryDirectory

from mcp import ClientSession
from mcp.client.sse import sse_client

import run as base

HERE = base.HERE
ARM = 'fallback'
SHELF_INSTRUCTION = (
    'Each document list is in descending dense rank. Use the question and each '
    'document title and description to choose up to three documents to open. '
    'Return a JSON array of document IDs in read priority for each item. If '
    'you cannot decide, take the first three. Do not answer the question.')
ANSWER_INSTRUCTION = (
    'Quote the supplied sources to answer each question as precisely as possible. '
    'Use only these passages. Return per item {"status":"complete|partial|not_found",'
    '"claims":[{"doc":"document ID","quote":"exact sentence from that document"}]}. '
    'For every requested fact that is available, choose the single whole sentence '
    'that most directly answers it. Prefer the current revision named or implied by the '
    'question. Use partial if restricted is true and give the available facts. For '
    'unrestricted questions use complete if any requested fact is supported, otherwise '
    'not_found and an empty claims list. Do not infer or add explanations.')


def check_instructions():
    """The recorded run builds these prompts from literals split across lines."""
    def normalize(text):
        return ''.join(text.split()).replace("'", '').replace('"', '')
    source = normalize((HERE / 'run.py').read_text(encoding='utf-8'))
    for text in (SHELF_INSTRUCTION, ANSWER_INSTRUCTION):
        if normalize(text) not in source:
            raise RuntimeError('Instruction text drifted from the recorded run')


def load(name):
    return json.loads((HERE / name).read_text(encoding='utf-8'))


def save(name, payload):
    (HERE / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n',
                             encoding='utf-8')


def modeled_calls(new_leaves, new_docs, tally):
    """Tool operations added by one expansion pass.

    The count follows the recorded run's reconstruction: one catalogue call to
    see the facet view, one scoped search per newly added leaf, one source read
    per newly selected document, and one shelf page per newly added leaf. A
    document already read in the first pass is not read again.
    """
    return 1 + len(new_leaves) + len(new_docs) + sum(tally[leaf] for leaf in new_leaves)


async def main():
    check_instructions()
    routes = load('routes.json')
    searches = load('searches.json')
    recorded = {(row['arm'], row['question_id']): row for row in load('trials.json')['trials']}
    started = time.perf_counter()
    os.environ.setdefault('NO_PROXY', '127.0.0.1,localhost')
    with TemporaryDirectory(prefix='hmrs-omp-e9-') as scratch:
        async with sse_client('http://127.0.0.1:8000/sse', sse_read_timeout=900) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=150)) as session:
                await session.initialize()
                runner = base.Experiment(session, scratch)
                await runner.catalog_cards()
                snapshot = load('metadata_snapshot.json')
                if runner.shelves != snapshot['shelves'] or runner.catalog != snapshot['catalog']:
                    raise RuntimeError('Live catalogue differs from the recorded snapshot')
                questions = runner.fixture['questions']

                expanded, cases = {}, {}
                for question in questions:
                    qid = question['id']
                    row = recorded[('hierarchical', qid)]
                    denied = question.get('denied_collections', [])
                    if denied or row['status'] == 'complete':
                        continue
                    scope = routes[qid]['hierarchical']
                    added = [leaf for leaf in routes[qid]['faceted'] if leaf not in scope]
                    union = [leaf for leaf in scope + added if leaf in routes[qid]['allowed']]
                    rank = runner.ranked(union, searches[qid])
                    cards = {card['id']: card for leaf in union for card in runner.shelves[leaf]}
                    expanded[qid] = {'scope': scope, 'added': added, 'union': union,
                                     'rank': [doc for doc, _ in rank]}
                    if rank:
                        cases[qid] = {'question': question['query'],
                                      'documents': [cards[doc] for doc, _ in rank]}
                picked = await runner.batches(SHELF_INSTRUCTION, cases, 'shelf_' + ARM)

                selections, sources, packs = {}, {}, {}
                for qid, value in expanded.items():
                    picks = runner.valid_ids(picked.get(qid), value['rank'], base.READ_LIMIT)
                    abstained = not picks and bool(value['rank'])
                    if abstained:
                        picks = value['rank'][:base.READ_LIMIT]
                    results = await asyncio.gather(*(runner.read(doc) for doc in picks),
                                                   return_exceptions=True)
                    read = {doc: item for doc, item in zip(picks, results)
                            if not isinstance(item, Exception)}
                    errors = [str(item) for item in results if isinstance(item, Exception)]
                    selections[qid] = {'picks': picks, 'abstained': abstained, 'errors': errors}
                    sources[qid] = read
                    packs[qid] = runner.pack([read[doc] for doc in picks if doc in read], False)

                answer_cases = {}
                for qid, value in expanded.items():
                    if not selections[qid]['errors'] and packs[qid]:
                        answer_cases[qid] = {'question': next(
                            q['query'] for q in questions if q['id'] == qid),
                            'restricted': False, 'passages': packs[qid]}
                answers = await runner.batches(ANSWER_INSTRUCTION, answer_cases, 'answer_' + ARM, 4)

                trials, trace = [], {}
                for question in questions:
                    qid = question['id']
                    row = recorded[('hierarchical', qid)]
                    trial = {key: row[key] for key in (
                        'question_id', 'question_class', 'expected', 'allowed_scope',
                        'expected_status', 'denied_collections')}
                    trial['arm'] = ARM
                    trial['selected_collections'] = row['selected_collections']
                    trial['read_sources'] = row['read_sources']
                    trial['evidence'] = row['evidence']
                    trial['errors'] = list(row['errors'])
                    trial['status'] = row['status']
                    trial['answer'] = row['answer']
                    first_chars = sum(len(source['text']) for source in row['read_sources'])
                    first_calls = row['metrics']['logical_tool_calls']
                    trial['metrics'] = {'logical_tool_calls': first_calls,
                                        'seen_source_bytes': sum(
                                            len(source['text'].encode('utf-8'))
                                            for source in row['read_sources']),
                                        'total_source_chars': first_chars,
                                        'returned_evidence_chars': sum(
                                            len(item['text']) for item in row['evidence'])}
                    detail = {'first_pass_status': row['status'],
                              'first_pass_scope': row['selected_collections'],
                              'expanded': qid in expanded}
                    if qid in expanded:
                        value = expanded[qid]
                        answer = answers.get(qid)
                        valid = (isinstance(answer, dict)
                                 and answer.get('status') in ('complete', 'partial', 'not_found')
                                 and isinstance(answer.get('claims'), list)
                                 and all(isinstance(claim, dict)
                                         and all(isinstance(claim.get(key), str) and claim[key]
                                                 for key in ('doc', 'quote'))
                                         for claim in answer['claims']))
                        usable = valid and not selections[qid]['errors'] and bool(packs[qid])
                        if usable:
                            read = [sources[qid][doc] for doc in selections[qid]['picks']
                                    if doc in sources[qid]]
                            new_docs = [source for source in read
                                        if source['doc'] not in
                                        {item['doc'] for item in row['read_sources']}]
                            added_chars = sum(len(source['text']) for source in new_docs)
                            added_calls = modeled_calls(value['added'], new_docs, runner.tally)
                            trial['selected_collections'] = value['union']
                            trial['read_sources'] = read
                            trial['evidence'] = packs[qid]
                            trial['errors'] = []
                            trial['status'] = answer['status']
                            trial['answer'] = answer
                            trial['metrics'] = {
                                'logical_tool_calls': first_calls + added_calls,
                                'seen_source_bytes': sum(len(source['text'].encode('utf-8'))
                                                         for source in row['read_sources'])
                                + sum(len(source['text'].encode('utf-8')) for source in new_docs),
                                'total_source_chars': first_chars + added_chars,
                                'returned_evidence_chars': sum(len(item['text'])
                                                               for item in packs[qid])}
                            detail.update({'second_pass_status': answer['status'],
                                           'second_pass_scope': value['union'],
                                           'added_leaves': value['added'],
                                           'second_pass_picks': selections[qid]['picks'],
                                           'second_pass_abstained': selections[qid]['abstained'],
                                           'new_documents': [source['doc'] for source in new_docs],
                                           'added_source_chars': added_chars,
                                           'added_tool_calls': added_calls})
                        else:
                            detail.update({'second_pass_status': 'unusable',
                                           'second_pass_errors': selections[qid]['errors'],
                                           'kept_first_pass': True})
                    trials.append(trial)
                    trace[qid] = detail

                save('trials-fallback.json', {'model': base.MODEL,
                                              'fixture_sha256': base.sha('fixture.json'),
                                              'trials': trials})
                save('fallback-trace.json', {'model': base.MODEL,
                                             'seconds': time.perf_counter() - started,
                                             'model_invocations': len(runner.batch_log),
                                             'questions': trace})
                save('model_calls_fallback.json', runner.batch_log)
                expanded_ids = sorted(expanded)
                print('expanded', len(expanded_ids), expanded_ids, flush=True)
                for qid in expanded_ids:
                    print(qid, json.dumps(trace[qid], ensure_ascii=False), flush=True)


if __name__ == '__main__':
    asyncio.run(main())
