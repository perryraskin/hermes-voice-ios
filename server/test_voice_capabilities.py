import asyncio
import unittest
from unittest.mock import AsyncMock

from live_hybrid import ReplyCheck
from live_context import host_capabilities
from voice_actions import phone_capabilities
from voice_capabilities import Capability, Effect, Catalog, Handler


class CapabilityTests(unittest.TestCase):
    def test_disabled_services_leave_no_tool_or_prompt(self):
        tools = Catalog([*phone_capabilities(lights=False),
                         *host_capabilities(activity=False, proposals=False)])
        for name in ('activity', 'draft', 'lights'):
            self.assertIsNone(tools.get(name))
            self.assertNotIn('"intent":"' + name + '"', tools.prompt())
        self.assertNotIn('T3', tools.descriptions())

    def test_model_cannot_assign_policy_or_change_dispatch(self):
        tools = Catalog([*phone_capabilities(lights=True),
                         *host_capabilities(activity=True, proposals=True)])
        self.assertFalse(tools.resolve({'intent': 'reminder', 'read_only': True}).read_only)
        self.assertIsNone(tools.resolve({'intent': 'lights', 'live_tool': 'activity'}))
        self.assertIsNone(tools.resolve({'intent': 'none', 'live_tool': 'weather'}))
        self.assertIsNone(tools.resolve({'intent': 'none', 'live_tool': 'unknown'}))
        self.assertIsNone(tools.resolve({'intent': 'analysis'}))
        self.assertIsNone(tools.resolve({'intent': []}))

    def test_extension_does_not_need_a_relay_exception(self):
        sample = Capability('library', Handler.SEARCH, Effect.READ, 'library catalog', 'Look up a book')
        tools = Catalog([sample])
        self.assertIs(tools.resolve({'intent': 'none', 'live_tool': 'library'}), sample)
        self.assertIn('library catalog', tools.descriptions())
        self.assertIn('Look up a book', tools.prompt())
        with self.assertRaises(ValueError):
            Catalog([sample, sample])


class PrecheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_reuse_only_matching_input(self):
        classify = AsyncMock(side_effect=[False, True])
        gate = ReplyCheck(classify)
        gate.prepare(1)
        gate.prepare(1)
        self.assertFalse(await gate.decide(1))
        classify.assert_awaited_once()
        await gate.discard(reset=True)
        gate.prepare(2)
        self.assertTrue(await gate.decide(3))
        self.assertEqual(classify.await_count, 2)

    async def test_correction_cancels_in_flight_check(self):
        started = asyncio.Event()
        async def check():
            started.set()
            await asyncio.Future()
        gate = ReplyCheck(check)
        gate.prepare(1)
        await asyncio.wait_for(started.wait(), 1)
        old = gate.pending
        await gate.discard()
        gate.prepare(2)
        self.assertTrue(old.cancelled())
        self.assertIsNone(gate.pending)
        gate.check = AsyncMock(return_value=True)
        self.assertTrue(await gate.decide(2))
