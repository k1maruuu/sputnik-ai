"""Compare agent loops offline, with identical scripted model/tool latency.

Run against the stage-1 and current trees using --project. No API, database,
Redis or Telegram calls are made. Timings are synthetic, not production SLOs.
"""

import argparse
import asyncio
import json
from pathlib import Path
from statistics import median
import sys
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


async def benchmark(args):
    sys.path.insert(0, str(args.project.resolve()))
    from app.agent.graph import Agent
    from app.agent.mcp import ToolServer, definitions
    from app.config import Settings
    from app.integrations.llm import Message

    delay = args.delay_ms / 1000

    def call(name, arguments, ident):
        return {'id': str(ident), 'type': 'function', 'function': {
            'name': name, 'arguments': json.dumps(arguments)}}

    def turn(names):
        return Message.model_validate({'tool_calls': [call(n, a, i) for i, (n, a) in enumerate(names)]})

    class OfflineClient:
        def __init__(self, server):
            self.server = server

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def connect(self):
            return self

        async def tools(self):
            return [{'type': 'function', 'function': {'name': t['name'],
                     'description': t['description'], 'parameters': t['inputSchema']}}
                    for t in definitions(self.server.user.role)]

        async def call(self, name, arguments):
            return await self.server.execute(name, arguments)

    read_names = ['get_weather', 'get_shopping_list', 'get_calendar_events', 'get_homework']
    scenarios = [('conversation', [Message(content='Привет!')]),
                 ('clarification', [Message(content='Во сколько?')]),
                 ('read', [turn([('get_shopping_list', {})]), Message(content='Проверено')]),
                 ('four_reads', [turn([(name, {}) for name in read_names]), Message(content='Проверено')])]
    for count in (1, 3, 5):
        scenarios.append((f'{count}_writes', [turn([('add_to_shopping_list', {'title': str(i)})
                                                   for i in range(count)]), Message(content='Готово')]))
    scenarios.append(('confirmation', [turn([('shopping_batch', {'scope': 'all', 'action': 'delete'})])]))
    report = []
    for label, responses in scenarios:
        runs = []
        for _ in range(args.repeat):
            settings = Settings(_env_file=None)
            user = SimpleNamespace(id=1, role='parent', family_id=2)
            svc = SimpleNamespace(u=user, cancel_pending_action=AsyncMock())
            queue = iter(responses)
            active = peak = 0

            async def chat(*a, **kw):
                await asyncio.sleep(delay)
                return next(queue)

            async def verify(*a, **kw):
                await asyncio.sleep(delay)
                return {'allow': True, 'answer': 'Проверено'}

            async def execute(name, arguments):
                nonlocal active, peak
                active += 1
                peak = max(active, peak)
                try:
                    await asyncio.sleep(delay)
                    if name == 'shopping_batch':
                        return {'status': 'confirmation_required', 'message': 'Подтвердите удаление.'}
                    data = {'title': arguments['title']} if name == 'add_to_shopping_list' else []
                    return {'status': 'success', 'data': data}
                finally:
                    active -= 1

            sessions = MagicMock()
            llm = SimpleNamespace(settings=settings, chat=AsyncMock(side_effect=chat),
                                  json=AsyncMock(side_effect=verify),
                                  cached_budget_mode=MagicMock(return_value='normal'))
            agent = Agent(llm, None, sessions)
            agent.journal = SimpleNamespace(receipts=AsyncMock(return_value=[]))
            server = ToolServer(sessions, None, agent.journal, settings, user, 2, 'benchmark')
            server.service = AsyncMock(return_value=svc)
            server.execute = AsyncMock(side_effect=execute)
            context = {'profile': {'actor': {'role': 'parent'}}, 'pending_confirmations': [], 'history': []}
            with patch('app.agent.graph.MCPClient', OfflineClient), patch('app.agent.graph.load_context',
                                                                          AsyncMock(return_value=context)):
                start = perf_counter()
                _, status = await agent._loop(server, label, None)
                elapsed = (perf_counter() - start) * 1000
            expected = 'waiting' if label == 'confirmation' else 'completed'
            if status != expected:
                raise RuntimeError(f'{label}: unexpected status {status}')
            runs.append((llm.chat.await_count + llm.json.await_count, server.execute.await_count, peak, elapsed))
        report.append({'scenario': label, 'llm_calls': runs[0][0], 'tool_calls': runs[0][1],
                       'peak_tools': runs[0][2], 'median_ms': round(median(x[3] for x in runs), 2)})
        if any(x[:3] != runs[0][:3] for x in runs):
            raise RuntimeError(f'{label}: inconsistent call counts')
    print(json.dumps({'repeat': args.repeat, 'simulated_delay_ms': args.delay_ms, 'scenarios': report}, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--repeat', type=int, default=5)
    parser.add_argument('--delay-ms', type=float, default=20)
    args = parser.parse_args()
    if args.repeat < 1 or args.delay_ms < 0:
        parser.error('repeat must be positive and delay-ms non-negative')
    asyncio.run(benchmark(args))
