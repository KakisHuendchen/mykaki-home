"""In-memory FastMCP consent tests. No Xiaomi profile, worker or network."""
import unittest
from unittest.mock import Mock, call, patch

from fastmcp import Client, FastMCP
from fastmcp.client.elicitation import ElicitResult

from automation_tools import attach_automations
from server_link import _allowed


TOOL = 'mijia_automation_audit'
CANCEL = '取消检查'
RULES = '仅允许本次检查规则'
USAGE = '本次检查规则并汇总执行次数'


class AuditConsent(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        network = self.enterContext(patch('socket.socket.connect', side_effect=AssertionError))
        self.addCleanup(network.assert_not_called)
        self.exchange = Mock(return_value={'ok': True, 'status': 'mocked'})
        self.owner = Mock(return_value=True)
        self.server = FastMCP('offline-consent')
        attach_automations(self.server, self.owner, exchange_fn=self.exchange)
        self.prompts = []

    def client(self, *answers):
        replies = iter(answers)

        async def respond(message, response_type, params, context):
            choices = params.requestedSchema['properties']['value']['enum']
            self.prompts.append((message, choices, self.exchange.call_count))
            answer = next(replies)
            return answer if isinstance(answer, ElicitResult) else {'value': answer}

        return Client(self.server, elicitation_handler=respond if answers else None)

    async def audit(self, client, **arguments):
        result = await client.call_tool(TOOL, arguments, timeout=5)
        return result.structured_content

    async def test_rules_only_is_the_default(self):
        async with self.client(RULES) as client:
            tool = next(t for t in await client.list_tools() if t.name == TOOL)
            self.assertTrue(tool.annotations.readOnlyHint)
            self.assertEqual(set(tool.inputSchema['properties']), {'home', 'include_usage'})
            self.assertIs(tool.inputSchema['properties']['include_usage']['default'], False)
            self.assertTrue((await self.audit(client))['ok'])
        [(prompt, choices, reads)] = self.prompts
        self.assertIn('不查执行记录', prompt)
        self.assertEqual(choices, [CANCEL, RULES])
        self.assertEqual(reads, 0)
        self.exchange.assert_called_once_with('audit', {'home': '', 'scope': 'rules'})

    async def test_each_call_requires_new_consent_and_may_reduce_scope(self):
        args = {'home': '模拟家庭', 'include_usage': True}
        async with self.client(USAGE, RULES, CANCEL) as client:
            self.assertTrue((await self.audit(client, **args))['ok'])
            self.assertTrue((await self.audit(client, **args))['ok'])
            self.assertEqual((await self.audit(client, **args))['status'], 'declined')
        self.assertEqual([reads for _, _, reads in self.prompts], [0, 1, 2])
        for prompt, choices, _ in self.prompts:
            self.assertIn(args['home'], prompt)
            self.assertIn('30天', prompt)
            self.assertIn('1000', prompt)
            self.assertEqual(choices, [CANCEL, RULES, USAGE])
        self.assertEqual(self.exchange.call_args_list, [
            call('audit', {'home': args['home'], 'scope': 'usage'}),
            call('audit', {'home': args['home'], 'scope': 'rules'}),
        ])

    async def test_decline_or_cancel_never_reads(self):
        async with self.client(ElicitResult(action='decline'), ElicitResult(action='cancel')) as client:
            for _ in range(2):
                result = await self.audit(client, include_usage=True)
                self.assertIs(result['ok'], False)
                self.assertEqual(result['status'], 'declined')
        self.assertEqual(len(self.prompts), 2)
        self.exchange.assert_not_called()

    async def test_unsupported_client_never_reads(self):
        async with self.client() as client:
            for usage in (False, True):
                result = await self.audit(client, include_usage=usage)
                self.assertIs(result['ok'], False)
                self.assertEqual(result['status'], 'authorization_required')
        self.exchange.assert_not_called()

    async def test_out_of_scope_or_invalid_answers_never_read(self):
        async with self.client(USAGE, True, 'yes') as client:
            for _ in range(3):
                self.assertIs((await self.audit(client))['ok'], False)
        self.assertEqual(len(self.prompts), 3)
        self.exchange.assert_not_called()

    async def test_arguments_cannot_substitute_for_consent(self):
        async with self.client(RULES) as client:
            for extra in ({'scope': 'usage'}, {'confirmed': True}, {'ctx': {}}):
                result = await client.call_tool(TOOL, extra, raise_on_error=False, timeout=5)
                self.assertTrue(result.is_error)
        self.assertEqual(self.prompts, [])
        self.exchange.assert_not_called()

    async def test_unsafe_home_is_not_displayed_or_read(self):
        async with self.client(RULES) as client:
            for home in ('a' * 101, '名字\n换行', '名字\u202e'):
                self.assertIs((await self.audit(client, home=home))['ok'], False)
        self.assertEqual(self.prompts, [])
        self.exchange.assert_not_called()

    async def test_owner_checked_before_prompt_and_again_before_read(self):
        self.owner.side_effect = [False, True, False]
        async with self.client(RULES) as client:
            for prompts in (0, 1):
                result = await client.call_tool(TOOL, {}, raise_on_error=False, timeout=5)
                self.assertTrue(result.is_error)
                self.assertEqual(len(self.prompts), prompts)
        self.assertEqual(self.owner.call_count, 3)
        self.exchange.assert_not_called()


class AuditRoute(unittest.TestCase):
    def test_only_scoped_audit_payloads_pass_the_paired_route(self):
        base = {'op': 'audit', 'home': '模拟家庭'}
        for scope in ('rules', 'usage'):
            self.assertTrue(_allowed('mijia_automation', dict(base, scope=scope)))
        for args in (base, dict(base, scope=True), dict(base, scope='all'),
                     dict(base, scope='usage', confirmed=True), dict(base, scope='rules', home=None),
                     dict(base, scope='usage', home='a' * 101), {'op': 'audit', 'scope': 'rules'}):
            self.assertFalse(_allowed('mijia_automation', args), args)


if __name__ == '__main__':
    unittest.main()
