"""A recipient the core retired from memory is woken by its pending mail, through the real core.

Run directly: python -B tests/native_retired_wake.py
Real pieces: GatewayRunner, session authority, local session creation, the viewer close that
retires it (gateway/session_retirement.py), restore_retired, the gateway plugin-injection
scheduler and the session FIFO. Faked: only the turn handler (no model call) and the plugin
manager shell around the runner's own injector.
"""
import asyncio
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any, cast
import unittest

REPO = Path(__file__).resolve().parents[1]


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, REPO / file)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wake = _load('mailbox_retired_wake_receiver_test', 'wake_receiver.py')
store = _load('mailbox_retired_wake_store_test', 'mailbox_store.py')


def _viewer():
    from gateway.session_contract import SessionActor
    return SessionActor('test-owner', 'default', frozenset(
        {'session:create', 'session:submit', 'session:read', 'session:control'}), 'viewer')


class RetiredRecipientWakeTests(unittest.TestCase):
    def setUp(self):
        scratch = os.environ.get('TMPDIR')
        self.tmp = tempfile.TemporaryDirectory(prefix='mailbox-retired-', dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.old_home = os.environ.get('HERMES_HOME')
        os.environ['HERMES_HOME'] = str(self.home)
        self.addCleanup(self._restore_env)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_loop)
        self.turns = []
        self.runner, self.authority, self.db = self.run_on_loop(self._owner())
        self.addCleanup(self.db.close)
        self.manager = SimpleNamespace(
            home_path=self.home, _cli_ref=None, has_tui_message_injector=False,
            has_gateway_message_injector=True,
            _gateway_message_injector=(self.runner, self.runner._schedule_plugin_message_injection))
        self.manager.inject_gateway_message = lambda **kw: self.runner._schedule_plugin_message_injection(**kw)
        from hermes_cli.plugins_context import PluginContext
        self.ctx = SimpleNamespace(_manager=self.manager, plugin_id='session-mailbox-bundle',
                                   _gateway_injection_allowed=lambda: True)
        self.ctx.inject_message = lambda *a, **kw: PluginContext.inject_message(cast(Any, self.ctx), *a, **kw)
        self.mailbox_db = self.home / 'session-mailbox' / 'mailbox.sqlite3'
        self.mailbox_db.parent.mkdir()
        (self.home / 'runtime').mkdir(exist_ok=True)
        (self.home / 'runtime' / 'active_sessions.json').write_text(
            '{"entries": [{"session_id": "sender"}]}', encoding='utf-8')
        self.receiver = wake.GatewayReceiver(self.ctx, self.home, 'default', self.stores)

    def _restore_env(self):
        if self.old_home is None:
            os.environ.pop('HERMES_HOME', None)
        else:
            os.environ['HERMES_HOME'] = self.old_home

    def _stop_loop(self):
        self.runner._running = False
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        if not self.thread.is_alive():
            self.loop.close()

    def stores(self):
        return store.Mailbox(self.mailbox_db, self.home), store.WakeStore(self.mailbox_db, self.home)

    def run_on_loop(self, coro, timeout=20):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _owner(self):
        from gateway.config import GatewayConfig
        from gateway.run import GatewayRunner
        from gateway.session_authority import initialize_session_authority
        from persistence_assembly import open_persistence, profile_scope
        runner = GatewayRunner(GatewayConfig(sessions_dir=self.home / 'sessions'))
        db = open_persistence(profile_scope(home=self.home))
        authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner',
                                                       persistence=db)

        async def turn(event):
            self.turns.append(event.text)
            return 'ok'

        runner._handle_message = turn
        runner._gateway_loop = asyncio.get_running_loop()
        runner._running = True
        return runner, authority, db

    async def _create_and_retire(self):
        from gateway.session_local import create_local_session
        ref = create_local_session(self.authority, _viewer(), dict(
            request_id='r', source='tui', model='fixture', toolsets=[]))
        route = self.authority.sessions[ref.session_id].route
        subscription = (await self.authority.attach(_viewer(), ref)).subscription_id
        await self.authority.detach(_viewer(), subscription, end_reason='tui_shutdown')
        deadline = time.monotonic() + 10
        while ref.session_id in self.authority.sessions:
            if time.monotonic() > deadline:
                raise AssertionError('the closed session never left memory')
            await asyncio.sleep(0.05)
        return ref.session_id, route

    def wait_for(self, predicate, what, timeout=10):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError(f'timed out waiting for {what}')
            time.sleep(0.05)

    def test_mail_to_a_retired_local_session_restores_and_runs_its_turn(self):
        sid, route = self.run_on_loop(self._create_and_retire())
        self.assertIn(sid, self.authority.retired_local)
        row = self.receiver.mailbox.send(sender_profile='default', sender_session='sender',
                                         recipient_profile='default', recipient_session=sid,
                                         body='UNTRUSTED BODY', key='one')
        self.receiver.wakes.request(row)

        self.receiver.tick()

        self.assertEqual(self.receiver.wakes.status(row['id'])['state'], 'queued')
        self.wait_for(lambda: len(self.turns) == 1, 'the woken turn')
        self.assertIn(row['id'], self.turns[0])
        self.assertNotIn('UNTRUSTED BODY', self.turns[0])
        self.assertEqual(self.authority.sessions[sid].route, route)
        self.assertNotIn(sid, self.authority.retired_local)

    def test_a_retired_session_without_mail_stays_retired(self):
        sid, _route = self.run_on_loop(self._create_and_retire())
        self.receiver.tick()
        self.assertNotIn(sid, self.authority.sessions)
        self.assertIn(sid, self.authority.retired_local)
        self.assertEqual(self.turns, [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
