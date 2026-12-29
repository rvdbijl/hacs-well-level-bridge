import asyncio
import datetime
import importlib
import sys
import types
import unittest
from unittest.mock import patch, AsyncMock, Mock

ha=types.ModuleType('homeassistant'); core=types.ModuleType('homeassistant.core'); util=types.ModuleType('homeassistant.util'); dt=types.ModuleType('homeassistant.util.dt')
core.HomeAssistant=object; core.callback=lambda fn:fn; dt.utcnow=lambda:datetime.datetime.now(datetime.timezone.utc); util.dt=dt
sys.modules.update({'homeassistant':ha,'homeassistant.core':core,'homeassistant.util':util,'homeassistant.util.dt':dt})
pkg=types.ModuleType('well_level_bridge'); pkg.__path__=[str(__import__('pathlib').Path(__file__).resolve().parent.parent/'custom_components'/'well_level_bridge')]; sys.modules['well_level_bridge']=pkg
mod=importlib.import_module('well_level_bridge.bridge')
filtering=importlib.import_module('well_level_bridge.filtering')

async def wait_until(fn, timeout=1.0):
    async with asyncio.timeout(timeout):
        while not fn(): await asyncio.sleep(.003)

class WatchdogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tasks=set(); self.servers=[]; self.bridges=[]
        self.patch=patch.multiple(mod, MIN_FRAME_IDLE_TIMEOUT=.10, FRAME_IDLE_INTERVALS=3, CONNECT_TIMEOUT=.12, CLOSE_TIMEOUT=.08, RETRY_DELAY=.022, MAX_FRAME_BUFFER=1024)
        self.patch.start(); self.addCleanup(self.patch.stop)
    async def asyncTearDown(self):
        for b in self.bridges: await asyncio.wait_for(b.async_stop(), .3)
        for s in self.servers: s.close(); await s.wait_closed()
        for t in self.tasks: t.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)
    async def start(self, handler):
        async def wrapped(r,w):
            t=asyncio.current_task(); self.tasks.add(t)
            try: await handler(r,w)
            except (BrokenPipeError,ConnectionResetError): pass
            finally:
                w.close()
                try: await w.wait_closed()
                except (OSError,RuntimeError): pass
        server=await asyncio.start_server(wrapped,'127.0.0.1',0); self.servers.append(server)
        b=mod.WellLevelBridge(types.SimpleNamespace(loop=asyncio.get_running_loop()),mod.BridgeConfig(host='127.0.0.1',port=server.sockets[0].getsockname()[1],connect_on_start=True,update_interval=.01, window_size=5))
        self.bridges.append(b); await b.async_start(); return b
    async def test_healthy_split_frames_continue(self):
        connections=0
        async def handler(r,w):
            nonlocal connections;connections+=1
            while True:
                w.write(b'76.50 F');await w.drain();await asyncio.sleep(.006);w.write(b't>>');await w.drain();await asyncio.sleep(.02)
        b=await self.start(handler); await wait_until(lambda:b.sample_count>=3); await asyncio.sleep(.18)
        self.assertEqual(connections,1);self.assertTrue(b.connected);self.assertIsNone(b.last_error);self.assertEqual(b.raw_value,-76.5);self.assertEqual(b.filtered_value,-76.5)
    async def test_silent_half_open_reconnects(self):
        connections=0; first_closed=asyncio.Event(); observed=[]
        async def handler(r,w):
            nonlocal connections;connections+=1
            if connections==1:
                w.write(b'80.00 Ft>>');await w.drain();await r.read();first_closed.set()
            else:
                while True:w.write(b'81.00 Ft>>');await w.drain();await asyncio.sleep(.02)
        b=await self.start(handler); b.async_add_listener(lambda:observed.append((b.connected,b.last_error,b.raw_value)))
        await wait_until(lambda:b.raw_value==-80);await wait_until(lambda:b.raw_value==-81)
        self.assertTrue(first_closed.is_set());self.assertGreaterEqual(connections,2);self.assertTrue(any(e and 'No valid' in e and not c for c,e,_ in observed));self.assertIsNone(b.last_error);self.assertTrue(b.connected)
    async def test_garbage_does_not_keep_connection_alive(self):
        connections=0
        async def handler(r,w):
            nonlocal connections;connections+=1
            while True:w.write(b'garbage>>' if connections==1 else b'77.00 Ft>>');await w.drain();await asyncio.sleep(.025)
        b=await self.start(handler);await wait_until(lambda:b.raw_value==-77);self.assertGreaterEqual(connections,2)
    async def test_eof_reconnects(self):
        connections=0
        async def handler(r,w):
            nonlocal connections;connections+=1
            w.write(b'79.00 Ft>>' if connections==1 else b'80.00 Ft>>');await w.drain()
            if connections>1: await r.read()
        b=await self.start(handler);await wait_until(lambda:b.raw_value==-80);self.assertGreaterEqual(connections,2)
    async def test_stop_cancels_silent_reader(self):
        async def handler(r,w): await r.read()
        b=await self.start(handler);await wait_until(lambda:b.connected);await asyncio.wait_for(b.async_stop(),.15);self.assertFalse(b.connected);self.assertIsNone(b._task);self.assertIsNone(b._writer)
    async def test_connect_timeout(self):
        b=mod.WellLevelBridge(types.SimpleNamespace(loop=asyncio.get_running_loop()),mod.BridgeConfig());
        async def slow(*args):await asyncio.sleep(10)
        with patch.object(mod.asyncio,'open_connection',slow):
            with self.assertRaisesRegex(ConnectionError,'TCP connection timed out'):await b._read_forever()
    async def test_close_timeout_aborts_transport(self):
        b=mod.WellLevelBridge(types.SimpleNamespace(loop=asyncio.get_running_loop()),mod.BridgeConfig());writer=Mock()
        async def slow():await asyncio.sleep(10)
        writer.wait_closed=slow
        await asyncio.wait_for(b._close_writer(writer),.15);writer.close.assert_called_once();writer.transport.abort.assert_called_once()
    async def test_unframed_buffer_bound(self):
        connections=0
        async def handler(r,w):
            nonlocal connections;connections+=1
            w.write(b'x'*1500 if connections==1 else b'79.50 Ft>>');await w.drain();await r.read()
        b=await self.start(handler);await wait_until(lambda:b.raw_value==-79.5);self.assertGreaterEqual(connections,2)
    async def test_filter_regression(self):
        self.assertEqual(filtering.interval_median([-80,-80,-200]),-80)
        f=filtering.WellLevelFilter(window_size=3,min_value=-250,max_value=-60,derivative_threshold=5)
        self.assertTrue(f.process(-80).accepted);self.assertFalse(f.process(-120).accepted);self.assertFalse(f.process(-121).accepted);self.assertTrue(f.process(-119).reacquired);self.assertEqual(f.last_accepted_value,-120)

if __name__=='__main__':unittest.main(verbosity=2)
