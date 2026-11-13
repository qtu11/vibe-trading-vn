"""Worker evidence survives ordinary batches and remains readable under pressure."""

import copy
import json

import pytest

from src.agent.tools import BaseTool, ToolRegistry
from src.providers.chat import LLMResponse, ToolCallRequest
from src.config.limits import truncate_tool_result
from src.swarm.context import COMPACT_HEADROOM, WorkerContext
from src.swarm.models import SwarmAgentSpec, SwarmTask
import src.swarm.worker as worker
from src.tools.read_file_tool import ReadFileTool


class _EvidenceTool(BaseTool):
    def __init__(self, name):
        self.name = name

    def execute(self, **kwargs):
        return json.dumps({'status': 'ok', 'observed': self.name, 'detail': 'actual evidence ' * 50})


def test_entire_batch_reaches_the_next_model_request(tmp_path, monkeypatch):
    names = ['get_financial_statements', 'get_fund_flow', 'get_margin_trading',
             'get_research_reports', 'get_stock_news', 'a', 'b', 'c', 'd', 'e']
    registry = ToolRegistry()
    for name in names:
        registry.register(_EvidenceTool(name))
    seen = []

    class Model:
        def stream_chat(self, messages, **kwargs):
            seen.append(copy.deepcopy(messages))
            if len(seen) == 1:
                return LLMResponse(tool_calls=[ToolCallRequest(id=n, name=n, arguments={}) for n in names])
            return LLMResponse(content='The evidence was collected for all requested dimensions. ' * 5)

        def close(self):
            pass

    monkeypatch.setattr(worker, 'ChatLLM', lambda **kwargs: Model())
    monkeypatch.setattr(worker, 'build_swarm_registry', lambda *args, **kwargs: registry)
    result = worker.run_worker(
        agent_spec=SwarmAgentSpec(id='analyst', role='Analyst', system_prompt='Read all evidence.',
                                  tools=names, max_iterations=3),
        task=SwarmTask(id='t', agent_id='analyst', prompt_template='Review the company.'),
        upstream_summaries={}, user_vars={}, run_dir=tmp_path,
    )
    assert result.status == 'completed'
    outputs = [m for m in seen[1] if m['role'] == 'tool']
    assert len(outputs) == 10
    assert [json.loads(m['content'])['observed'] for m in outputs] == names


def _pressured(tmp_path, *, can_read=True):
    context = WorkerContext(model='deepseek-v4-pro', artifact_dir=tmp_path, can_read_files=can_read)
    context.max_tokens = 12_000
    messages = [{'role': 'system', 'content': 'Analyze the supplied observations.'}]
    for i in range(4):
        messages.append({'role': 'tool', 'tool_call_id': f'old-{i}', 'name': 'probe',
                         'content': f'old observation {i} ' + 'x' * 16_000})
    context.observe(messages, [], {'input_tokens': 19_000})
    for i in range(2):
        messages.append({'role': 'tool', 'tool_call_id': f'new-{i}', 'name': 'probe',
                         'content': 'fresh observation ' + 'y' * 1_000})
        context.pending.add(f'new-{i}')
    return context, messages


def test_pressure_saves_old_results_and_keeps_the_fresh_batch(tmp_path, monkeypatch):
    monkeypatch.setenv('VIBE_TRADING_ALLOWED_RUN_ROOTS', str(tmp_path))
    context, messages = _pressured(tmp_path)
    originals = {m['tool_call_id']: m['content'] for m in messages[1:]}
    receipts = context.compact(messages, [])
    assert receipts
    assert context.tokens(messages, []) <= context.budget(messages, []).micro_at
    for receipt in receipts:
        assert receipt['tool_call_id'].startswith('old-')
        parts = []
        for path in receipt['paths']:
            read = json.loads(truncate_tool_result(ReadFileTool().execute(path=path, run_dir=str(tmp_path))))
            assert read['status'] == 'ok'
            parts.append(read['content'])
        assert ''.join(parts) == originals[receipt['tool_call_id']]
    assert messages[-1]['content'] == originals['new-1']
    assert messages[-2]['content'] == originals['new-0']
    assert context.compact(messages, []) == []


def test_compaction_leaves_headroom_instead_of_oscillating_on_the_trigger(tmp_path, monkeypatch):
    """Compacting exactly onto the trigger makes the next iteration cross it again.

    Every crossing rewrites the message prefix, which invalidates the
    provider's prompt cache and forces a full re-prefill on the next model
    call. Measured on a live TCB review, the worker offloaded on 7 of 8
    consecutive iterations and those re-prefills cost about 30% of the role's
    wall clock, so a compaction pass must leave real headroom.
    """
    monkeypatch.setenv('VIBE_TRADING_ALLOWED_RUN_ROOTS', str(tmp_path))
    context, messages = _pressured(tmp_path)
    trigger = context.budget(messages, []).micro_at

    receipts = context.compact(messages, [])

    assert receipts
    assert context.tokens(messages, []) <= trigger * COMPACT_HEADROOM
    # A second pass right after must find nothing left to offload: the first
    # pass already moved the prompt well below the trigger.
    assert context.compact(messages, []) == []
    assert context.tokens(messages, []) <= trigger * COMPACT_HEADROOM

    # The next iteration's ordinary growth must not trigger another rewrite
    # either. On the live TCB run the worker offloaded on 7 of 8 consecutive
    # iterations, and each rewrite invalidated the provider's prompt cache.
    messages.append({'role': 'tool', 'tool_call_id': 'new-2', 'name': 'probe',
                     'content': 'fresh observation ' + 'z' * 2_000})
    assert context.compact(messages, []) == []
    # Only once the headroom is consumed again does a rewrite happen.
    messages.append({'role': 'tool', 'tool_call_id': 'new-3', 'name': 'probe',
                     'content': 'fresh observation ' + 'z' * 40_000})
    assert context.compact(messages, []) != []


def test_offloaded_file_read_does_not_invite_a_read_back_loop(tmp_path, monkeypatch):
    """A read-back that tells the model to read the file again starts a cycle.

    Offloading a file read with the ordinary "use read_file on these parts"
    marker makes the model re-read the recovered file, whose result is then
    offloaded again on the next pass. The file marker must state that the text
    was already read and ask for a re-read only when the analysis needs it.
    """
    monkeypatch.setenv('VIBE_TRADING_ALLOWED_RUN_ROOTS', str(tmp_path))
    context, messages = _pressured(tmp_path)
    for message in messages[1:]:
        message['name'] = 'read_file'

    receipts = context.compact(messages, [])

    assert receipts
    offloaded = [m for m in messages if m['content'].startswith('[Worker context file saved: ')]
    assert offloaded
    for message in offloaded:
        assert 'Use read_file on these parts' not in message['content']
        assert 'was read earlier' in message['content']
    # The ordinary marker is reserved for results that were not read back.
    assert not any(m['content'].startswith('[Worker context result saved: ') for m in offloaded)


@pytest.mark.parametrize('cause', ['no-reader', 'write-failure'])
def test_unrecoverable_results_are_never_discarded(tmp_path, monkeypatch, cause):
    context, messages = _pressured(tmp_path, can_read=cause != 'no-reader')
    before = copy.deepcopy(messages)
    if cause == 'write-failure':
        def refuse(*args, **kwargs):
            raise OSError('unwritable')
        monkeypatch.setattr('src.agent.result_artifacts._write_original', refuse)
    assert context.compact(messages, []) == []
    assert messages == before
    assert context.tokens(messages, []) > context.budget(messages, []).total


def test_real_usage_and_schema_growth_are_counted(tmp_path):
    context = WorkerContext(model='deepseek-v4-pro', artifact_dir=tmp_path, can_read_files=False)
    messages = [{'role': 'system', 'content': 's'}, {'role': 'user', 'content': 'q'}]
    schemas = [{'type': 'function', 'description': 'large schema ' * 500}]
    assert context.tokens(messages, schemas) > context.tokens(messages, []) + 1000
    context.observe(messages, schemas, {'input_tokens': 150_000})
    assert context.tokens(messages, schemas) == 150_000
    assert context.tokens(messages, []) < 150_000
    context.max_tokens = 100_000
    assert context.tokens(messages, schemas) > context.budget(messages, schemas).total


def test_result_parts_survive_json_escaping_and_redact_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv('VIBE_TRADING_ALLOWED_RUN_ROOTS', str(tmp_path))
    from src.tools.redaction import redact_tool_result
    context, messages = _pressured(tmp_path)
    messages[1]['content'] = json.dumps({'api_key': 'private-value', 'evidence': '\\"\n' * 5000})
    original = redact_tool_result(messages[1]['content'])
    receipts = context.compact(messages, [])
    saved = next(r for r in receipts if r['tool_call_id'] == 'old-0')
    parts = [json.loads(truncate_tool_result(ReadFileTool().execute(path=p, run_dir=str(tmp_path))))['content']
             for p in saved['paths']]
    assert ''.join(parts) == original
    assert 'private-value' not in ''.join(parts)


def test_context_file_symlink_cannot_redirect_writes(tmp_path):
    context, messages = _pressured(tmp_path / 'worker')
    context.artifact_dir.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    try:
        (context.artifact_dir / 'context-results').symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, 'winerror', None) == 1314:
            pytest.skip('Windows requires a symlink privilege unavailable to this test process')
        raise
    before = copy.deepcopy(messages)
    assert context.compact(messages, []) == []
    assert messages == before
    assert list(outside.iterdir()) == []


def test_upstream_context_carries_an_excerpt_and_a_pointer_to_the_full_text():
    """A role must be able to read the whole upstream analysis, not a digest.

    The editor of a review inherits three upstream analyses. Carrying all of
    them in the prompt started it at ~86,000 provider tokens of a 102,400
    window, so the runtime now hands over an excerpt plus a copy of the full
    text in the role's own workspace.
    """
    from src.swarm.worker import build_worker_prompt

    full = "FINDING " + ("detail " * 4_000)
    spec = SwarmAgentSpec(id='editor', role='Editor', system_prompt='Edit {upstream_context}',
                           tools=['read_file'], max_iterations=5)
    prompt = build_worker_prompt(
        spec,
        {'critique': full},
        '',
        upstream_files={'critique': 'C:/run/upstream/critique.md'},
    )

    assert 'read_file: C:/run/upstream/critique.md' in prompt
    assert full[:200] in prompt


def test_worker_meter_scales_growth_by_the_providers_real_tokenization(tmp_path):
    """New content must be counted the way the provider counts it.

    The local ``chars/4`` estimate was more than 2x optimistic on the
    Vietnamese research prompts: the worker believed it was at 44,000 tokens
    while the provider counted 95,582, so it never compacted in time and the
    request died on a size check.
    """
    from src.agent.context_budget import estimate_tokens

    context = WorkerContext(model='deepseek-v4.1-flash-1017', artifact_dir=tmp_path,
                            can_read_files=False)
    messages = [{'role': 'system', 'content': 'x' * 4_000}]
    local = estimate_tokens(messages)
    context.observe(messages, [], {'input_tokens': local * 2})

    grown = messages + [{'role': 'tool', 'content': 'y' * 4_000}]
    local_growth = estimate_tokens(grown) - local
    reported = context.tokens(grown, [])

    assert reported > local * 2 + local_growth


def test_worker_refuses_over_budget_request_without_discarding_fresh_results(tmp_path, monkeypatch):
    registry = ToolRegistry()
    registry.register(_EvidenceTool('probe'))
    calls = []

    class Model:
        def stream_chat(self, messages, **kwargs):
            calls.append(copy.deepcopy(messages))
            return LLMResponse(tool_calls=[ToolCallRequest(id='fresh', name='probe', arguments={})],
                               usage_metadata={'input_tokens': 999_999, 'output_tokens': 10})

        def close(self):
            pass

    monkeypatch.setattr(worker, 'ChatLLM', lambda **kwargs: Model())
    monkeypatch.setattr(worker, 'build_swarm_registry', lambda *args, **kwargs: registry)
    result = worker.run_worker(
        agent_spec=SwarmAgentSpec(id='a', role='Analyst', system_prompt='Analyze.', tools=['probe'], max_iterations=3),
        task=SwarmTask(id='t', agent_id='a', prompt_template='Read.'),
        upstream_summaries={}, user_vars={}, run_dir=tmp_path,
    )
    assert len(calls) == 1
    assert result.status == 'token_limit'
    messages = json.loads(next(tmp_path.rglob('messages.json')).read_text(encoding='utf-8'))
    assert json.loads(messages[-1]['content'])['observed'] == 'probe'


def test_emergency_compaction_frees_small_results_too(tmp_path, monkeypatch):
    """A transcript of many small results still overflows and must be rescued.

    On the live TCB review that killed the domain analyst, all 78 tool
    results were under 1,000 characters, so the emergency pass had nothing it
    was allowed to move: the task died with `token_limit` at 103,648 tokens.
    A tight window reproduces that shape.
    """
    monkeypatch.setenv('VIBE_TRADING_ALLOWED_RUN_ROOTS', str(tmp_path))
    monkeypatch.setattr(worker, '_MAX_TOKEN_ESTIMATE', 15_000)

    class _SmallTool(BaseTool):
        name = 'probe'

        def execute(self, **kwargs):
            return json.dumps({'status': 'ok', 'detail': 'x' * 600})

    registry = ToolRegistry()
    registry.register(_SmallTool())
    registry.register(ReadFileTool())
    calls: list = []
    events: list = []

    class Model:
        def stream_chat(self, messages, **kwargs):
            calls.append(copy.deepcopy(messages))
            if len(calls) == 1:
                return LLMResponse(
                    tool_calls=[ToolCallRequest(id=f'probe-{i}', name='probe', arguments={})
                                for i in range(7)],
                    # The provider counts this prompt at well above the local
                    # chars/4 estimate, exactly as it does for real research
                    # content with Vietnamese text and long URLs.
                    usage_metadata={'input_tokens': 12_800, 'output_tokens': 10},
                )
            return LLMResponse(content='The filings support the risk assessment.')

        def close(self):
            pass

    monkeypatch.setattr(worker, 'ChatLLM', lambda **kwargs: Model())
    monkeypatch.setattr(worker, 'build_swarm_registry', lambda *args, **kwargs: registry)
    result = worker.run_worker(
        agent_spec=SwarmAgentSpec(
            id='a', role='Analyst', system_prompt='Analyze.',
            tools=['probe', 'read_file'], max_iterations=4,
        ),
        task=SwarmTask(id='t', agent_id='a', prompt_template='Read.'),
        upstream_summaries={}, user_vars={}, run_dir=tmp_path,
        event_callback=events.append,
    )

    assert result.status == 'completed', result.error
    emergency = [event for event in events if event.type == 'worker_context_emergency_compaction']
    assert emergency
    assert len(emergency[0].data['results']) == 7


def test_worker_compacts_an_over_budget_prompt_instead_of_dying(tmp_path, monkeypatch):
    """A prompt that outgrew the window must be rescued, not fatal.

    Measured on a live TCB review, the critical reviewer died at 104,887
    prompt tokens against a 102,400 limit: 21 iterations of evidence work
    were lost to a size check, and the whole review failed with it.
    """
    monkeypatch.setenv('VIBE_TRADING_ALLOWED_RUN_ROOTS', str(tmp_path))

    class _BigTool(BaseTool):
        name = 'probe'

        def execute(self, **kwargs):
            return json.dumps({'status': 'ok', 'detail': 'x' * 8_000})

    registry = ToolRegistry()
    registry.register(_BigTool())
    registry.register(ReadFileTool())
    calls: list = []
    events: list = []

    class Model:
        def stream_chat(self, messages, **kwargs):
            calls.append(copy.deepcopy(messages))
            if len(calls) == 1:
                return LLMResponse(
                    tool_calls=[ToolCallRequest(id='probe-1', name='probe', arguments={})],
                    usage_metadata={'input_tokens': 101_000, 'output_tokens': 10},
                )
            return LLMResponse(content='The filing evidence supports the risk assessment.')

        def close(self):
            pass

    monkeypatch.setattr(worker, 'ChatLLM', lambda **kwargs: Model())
    monkeypatch.setattr(worker, 'build_swarm_registry', lambda *args, **kwargs: registry)
    result = worker.run_worker(
        agent_spec=SwarmAgentSpec(
            id='a', role='Analyst', system_prompt='Analyze.',
            tools=['probe', 'read_file'], max_iterations=4,
        ),
        task=SwarmTask(id='t', agent_id='a', prompt_template='Read.'),
        upstream_summaries={}, user_vars={}, run_dir=tmp_path,
        event_callback=events.append,
    )

    assert result.status == 'completed', result.error
    assert any(event.type == 'worker_context_emergency_compaction' for event in events)


@pytest.mark.parametrize('tools', [['get_market_data'], ['write_file']])
def test_prompt_names_actual_iteration_budget(tools):
    spec = SwarmAgentSpec(id='a', role='Analyst', system_prompt='Analyze.', tools=tools, max_iterations=7)
    prompt = worker.build_worker_prompt(spec, {}, '')
    assert 'at most 7 model iterations' in prompt
    assert 'HARD LIMIT of 20 tool calls' not in prompt


def test_write_only_role_is_not_asked_to_run_scripts():
    """A role with write_file but no shell must not get the script workflow.

    `deep_research_review` grants write_file but no bash, so the analyst was
    told to "write ONE focused Python script ... run it with bash" and to
    produce report.md. Both instructions were impossible and cost wasted
    iterations in every review.
    """
    spec = SwarmAgentSpec(
        id='a', role='Analyst', system_prompt='Analyze.',
        tools=['read_url', 'read_file', 'write_file'], max_iterations=7,
    )
    prompt = worker.build_worker_prompt(spec, {}, '')

    assert 'run it with `bash' not in prompt
    assert 'You MUST call `write_file` with path `report.md`' not in prompt
    assert 'no shell in this role' in prompt
    assert 'Never repeat a tool call with identical arguments' in prompt


def test_script_role_keeps_the_script_workflow():
    spec = SwarmAgentSpec(
        id='a', role='Analyst', system_prompt='Analyze.',
        tools=['read_url', 'write_file', 'bash'], max_iterations=7,
    )
    prompt = worker.build_worker_prompt(spec, {}, '')

    assert 'run it with `bash' in prompt
    assert 'You MUST call `write_file` with path `report.md`' in prompt
