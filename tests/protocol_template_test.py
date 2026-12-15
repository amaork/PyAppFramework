# -*- coding: utf-8 -*-
import socket
import struct
import threading
import time
import typing
import unittest
from unittest import mock

from ..protocol.template import (
    CommunicationController,
    CommunicationControllerConnectError,
    CommunicationEvent,
    CommunicationObject,
    CommunicationObjectDecodeError,
)
from ..protocol.transmit import (
    TCPClientTransmit,
    TCPServerTransmit,
    TCPSocketTransmit,
    Transmit,
    TransmitException,
    TransmitWarning,
)


class FakeRequest(CommunicationObject):
    def __lt__(self, other):
        return id(self) < id(other)

    def to_bytes(self) -> bytes:
        return self.raw

    @classmethod
    def from_bytes(cls, obj, data: bytes):
        return cls(data)


class FakePeriodicRequest(FakeRequest):
    def is_periodic(self) -> bool:
        return True


class FakeResponse(FakeRequest):
    @classmethod
    def from_bytes(cls, obj, data: bytes):
        if data == b'decode-error':
            raise CommunicationObjectDecodeError('invalid test response')
        return cls(data)


class FakeTransmit(Transmit):
    def __init__(self):
        super().__init__()
        self.responses = []
        self.tx_data = []
        self.rx_timeouts = []
        self.rx_gate = threading.Event()
        self.rx_gate.set()
        self.rx_entered = threading.Event()

    def tx(self, data: bytes) -> bool:
        self.tx_data.append(data)
        return True

    def rx(self, size: int, timeout: float = 0.0) -> bytes:
        self.rx_timeouts.append(timeout)
        self.rx_entered.set()
        self.rx_gate.wait(2.0)
        response = self.responses.pop(0) if self.responses else TransmitWarning('Receive data timeout!')
        if isinstance(response, Exception):
            raise response
        return response

    def flush(self):
        pass

    def disconnect(self):
        self._connected.clear()

    def set_timeout(self, timeout: float):
        self._timeout = timeout

    def connect(self, address: Transmit.Address, timeout: float) -> bool:
        return self._update(address, timeout, True)


class SlowTimeoutTransmit(FakeTransmit):
    """Receive like a real UART: block for the whole budget then report a timeout"""

    def rx(self, size: int, timeout: float = 0.0) -> bytes:
        self.rx_timeouts.append(timeout)
        self.rx_entered.set()
        time.sleep(timeout or self.timeout)
        raise TransmitWarning('Receive data timeout!')


class FakeController(CommunicationController):
    SimulateWithoutResponse = object()

    def __init__(self, transmit: Transmit, events: typing.Optional[list] = None,
                 fetch_state_period: float = 3600.0, retry: int = 3,
                 request_cls: typing.Type[CommunicationObject] = FakeRequest):
        super().__init__(
            CommunicationEvent, request_cls, FakeResponse, transmit,
            response_max_length=1024, fetch_state_period=fetch_state_period,
            event_callback=lambda event: events.append(event) if events is not None else None,
            retry=retry, debug_mode=True
        )
        self.simulate = None

    def _fetch_state(self, task):
        pass

    def _simulate_handle(self, request: CommunicationObject) -> bool:
        if self.simulate is None:
            return False
        if self.simulate is not self.SimulateWithoutResponse:
            request.set_response(self.simulate)
        return True

    def _response_handle(self, request: CommunicationObject, response: CommunicationObject):
        request.set_response(response.raw)

    def _section_check(self, request: CommunicationObject, response: CommunicationObject, cost_time: float) -> bool:
        return response.raw != b'bad-response'


class CommunicationObjectTest(unittest.TestCase):
    def test_direct_response_does_not_require_mark_sent(self):
        request = FakeRequest(b'request')
        request.set_response(False)
        self.assertIs(request.wait_response(0.01), False)

    def test_cancel_wakes_queued_waiter(self):
        request = FakeRequest(b'request')
        result = []

        waiter = threading.Thread(target=lambda: result.append(request.wait_response(5.0)))
        waiter.start()
        request.cancel()
        waiter.join(0.5)

        self.assertFalse(waiter.is_alive())
        self.assertEqual(result, [None])
        self.assertTrue(request.is_cancelled())

    def test_configure_split_timeout_after_send(self):
        request = FakeRequest(b'request')
        request.mark_sent()
        request.configure_timeout(0.05, queue_timeout=0.5, request_timeout=0.5)
        remaining = request.remaining_time()
        self.assertIsNotNone(remaining)
        self.assertGreater(remaining, 0.0)
        self.assertLessEqual(remaining, 0.5)

    def test_request_without_timeout_has_no_deadline(self):
        # Asynchronous requests are sent without any wait, they have no deadline
        request = FakeRequest(b'request')
        self.assertIsNone(request.remaining_time())

    def test_mark_sent_after_cancel_is_rejected(self):
        request = FakeRequest(b'request')
        request.cancel()
        self.assertFalse(request.mark_sent())
        self.assertTrue(request.is_cancelled())


class CommunicationControllerTest(unittest.TestCase):
    def setUp(self):
        self.transmit = FakeTransmit()
        self.events = []
        self.controller = FakeController(self.transmit, self.events)
        self.controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self.transmit.rx_gate.set()
        self.controller.task_disconnect(False)
        self.controller._tasklet.destroy()

    def _wait_idle(self):
        deadline = time.perf_counter() + 1.0
        while time.perf_counter() < deadline:
            if self.controller._active_request is None and self.controller._queue.empty():
                return
            time.sleep(0.01)
        self.fail('communication controller did not become idle')

    def test_legacy_sync_response_and_io_timeout(self):
        self.transmit.responses = [b'ok', False]
        self.assertEqual(self.controller.send_sync_request(b'ok', timeout=1.0), b'ok')
        self.assertIs(self.controller.send_sync_request(b'anything', timeout=1.0), False)
        self.assertTrue(all(0.0 < timeout <= 0.05 for timeout in self.transmit.rx_timeouts))

    def test_legacy_queue_timeout_cancels_before_send(self):
        self.transmit.rx_gate.clear()
        self.transmit.responses = [b'first', b'second']
        self.controller.send_async_request(b'first')
        self.assertTrue(self.transmit.rx_entered.wait(1.0))

        result = self.controller.send_sync_request(b'second', timeout=0.05)
        self.transmit.rx_gate.set()
        self._wait_idle()

        self.assertIsNone(result)
        self.assertEqual(self.transmit.tx_data, [b'first'])

    def test_split_deadline_excludes_queue_wait(self):
        self.transmit.rx_gate.clear()
        self.transmit.responses = [b'first', b'ok']
        self.controller.send_async_request(b'first')
        self.assertTrue(self.transmit.rx_entered.wait(1.0))

        releaser = threading.Timer(0.1, self.transmit.rx_gate.set)
        releaser.start()
        self.addCleanup(releaser.join)
        result = self.controller.send_sync_request(
            b'ok', timeout=0.05, queue_timeout=0.5, request_timeout=0.5
        )

        self.assertEqual(result, b'ok')
        self.assertEqual(self.transmit.tx_data, [b'first', b'ok'])

    def test_request_timeout_stops_retries(self):
        result = self.controller.send_sync_request(
            b'request', timeout=0.5, queue_timeout=0.5, request_timeout=0.05
        )
        self.assertIsNone(result)
        self._wait_idle()
        self.assertEqual(self.transmit.tx_data, [b'request'])

        time.sleep(0.1)
        self.assertEqual(self.transmit.tx_data, [b'request'])

    def test_response_failures_have_bounded_retries(self):
        cases = (
            [b'bad-response'] * 3,
            [b'decode-error'] * 3,
            [TransmitWarning('Crc16 verify failed')] * 3,
        )
        for responses in cases:
            with self.subTest(responses=responses):
                self.transmit.responses = list(responses)
                tx_count = len(self.transmit.tx_data)
                result = self.controller.send_sync_request(b'request', timeout=1.0)
                self.assertIsNone(result)
                self.assertEqual(len(self.transmit.tx_data) - tx_count, 3)

    def test_disconnect_wakes_queued_waiter(self):
        self.transmit.rx_gate.clear()
        self.transmit.responses = [b'first']
        self.controller.send_async_request(b'first')
        self.assertTrue(self.transmit.rx_entered.wait(1.0))

        result = []
        waiter = threading.Thread(
            target=lambda: result.append(self.controller.send_sync_request(b'second', timeout=5.0))
        )
        waiter.start()
        deadline = time.perf_counter() + 1.0
        while self.controller._queue.empty() and time.perf_counter() < deadline:
            time.sleep(0.01)

        self.controller.disconnect()
        waiter.join(0.5)
        self.transmit.rx_gate.set()

        self.assertFalse(waiter.is_alive())
        self.assertEqual(result, [None])
        self.assertEqual(self.transmit.tx_data, [b'first'])

    def test_timeout_reported_once_on_give_up(self):
        result = self.controller.send_sync_request(b'request', timeout=5.0)

        self.assertIsNone(result)
        types = [event.type for event in self.events]
        self.assertEqual(types.count(CommunicationEvent.Type.Timeout), 1)
        self.assertEqual(types.count(CommunicationEvent.Type.Warning), 0)
        # One request is one timeout, not one per attempt
        self.assertEqual(self.controller._timeout_cnt.data, 1)
        self.assertNotIn(CommunicationEvent.Type.Disconnected, types)
        self.assertTrue(self.controller.is_timeout())

    def test_cancelled_request_does_not_report_timeout(self):
        transmit = SlowTimeoutTransmit()
        events = []
        controller = FakeController(transmit, events)
        controller.connect(('fake', 0), 0.1)
        self.addCleanup(self._destroy, controller)

        result = controller.send_sync_request(
            b'request', timeout=0.2, queue_timeout=5.0, request_timeout=0.15
        )

        self.assertIsNone(result)
        types = [event.type for event in events]
        self.assertNotIn(CommunicationEvent.Type.Timeout, types)
        self.assertNotIn(CommunicationEvent.Type.Warning, types)
        # The timeout still has to be counted although nobody waits anymore
        self.assertTrue(controller.is_timeout())

    def test_queue_timeout_requires_request_timeout(self):
        with self.assertRaises(ValueError):
            self.controller.send_sync_request(b'request', timeout=1.0, queue_timeout=1.0)

    def test_retry_exhaustion_returns_before_deadline(self):
        start = time.perf_counter()
        result = self.controller.send_sync_request(b'request', timeout=10.0)

        self.assertIsNone(result)
        self.assertLess(time.perf_counter() - start, 1.5)

    def test_disconnect_blocks_new_requests(self):
        self.controller.disconnect()

        self.assertIsNone(self.controller.send_sync_request(b'after-disconnect', timeout=0.2))
        self.assertEqual(self.transmit.tx_data, [])

    def test_disconnect_cancels_active_request(self):
        self.transmit.rx_gate.clear()
        self.transmit.responses = [b'active']
        result = []
        waiter = threading.Thread(
            target=lambda: result.append(self.controller.send_sync_request(b'active', timeout=5.0))
        )
        waiter.start()
        self.assertTrue(self.transmit.rx_entered.wait(1.0))

        start = time.perf_counter()
        self.controller.disconnect()
        waiter.join(0.5)
        elapsed = time.perf_counter() - start
        self.transmit.rx_gate.set()

        self.assertFalse(waiter.is_alive())
        self.assertEqual(result, [None])
        self.assertLess(elapsed, 0.5)

    def test_pending_disconnect_does_not_break_reconnect(self):
        transmit = FakeTransmit()
        controller = FakeController(transmit, fetch_state_period=0.1)
        controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._destroy, controller)

        controller.disconnect()
        self.assertTrue(controller.connect(('fake', 0), 0.05))
        time.sleep(0.3)

        self.assertTrue(transmit.connected)
        self.assertTrue(controller.connected)

    def test_repeated_disconnect_keeps_one_pending_task(self):
        transmit = FakeTransmit()
        controller = FakeController(transmit, fetch_state_period=0.1)
        controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._destroy, controller)

        controller.disconnect()
        controller.disconnect()
        self.assertTrue(controller.connect(('fake', 0), 0.05))
        time.sleep(0.3)

        # The second disconnect must not leave a task behind to tear down the
        # connection that was re-established in the meantime
        self.assertTrue(transmit.connected)

    def test_connect_failure_keeps_communication_disabled(self):
        self.controller.disconnect()
        with mock.patch.object(self.transmit, 'connect', side_effect=TransmitException('connect failed')):
            with self.assertRaises(CommunicationControllerConnectError):
                self.controller.connect(('fake', 0), 0.05)

        tx_count = len(self.transmit.tx_data)
        self.assertIsNone(self.controller.send_sync_request(b'after-failed-connect', timeout=0.2))
        self.assertEqual(len(self.transmit.tx_data), tx_count)

    def test_periodic_timeout_is_neither_retried_nor_reported(self):
        transmit = FakeTransmit()
        events = []
        controller = FakeController(transmit, events, request_cls=FakePeriodicRequest)
        controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._destroy, controller)

        result = controller.send_sync_request(b'periodic', timeout=1.0)

        self.assertIsNone(result)
        self.assertEqual(transmit.tx_data, [b'periodic'])
        types = [event.type for event in events]
        self.assertNotIn(CommunicationEvent.Type.Timeout, types)
        self.assertNotIn(CommunicationEvent.Type.Warning, types)
        self.assertNotIn(CommunicationEvent.Type.CommunicationLost, types)
        # A periodic timeout is still counted, so an idle link loss is detected
        self.assertTrue(controller.is_timeout())
        self.assertEqual(controller._timeout_cnt.data, 1)

    def test_simulated_request_completes_without_sending(self):
        transmit = FakeTransmit()
        controller = FakeController(transmit)
        controller.connect(('fake', 0), 0.05, enable_sim=True)
        self.addCleanup(self._destroy, controller)

        controller.simulate = b'simulated'
        self.assertEqual(controller.send_sync_request(b'request', timeout=0.5), b'simulated')

        controller.simulate = FakeController.SimulateWithoutResponse
        self.assertIsNone(controller.send_sync_request(b'request', timeout=0.5))

        self.assertEqual(transmit.tx_data, [])

    def test_timeout_counter_reports_communication_lost(self):
        transmit = FakeTransmit()
        events = []
        controller = FakeController(transmit, events, retry=1)
        controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._destroy, controller)

        for _ in range(3):
            self.assertIsNone(controller.send_sync_request(b'request', timeout=5.0))

        types = [event.type for event in events]
        self.assertEqual(types.count(CommunicationEvent.Type.Timeout), 3)
        self.assertEqual(types.count(CommunicationEvent.Type.CommunicationLost), 1)
        self.assertNotIn(CommunicationEvent.Type.Disconnected, types)
        self.assertEqual(controller._timeout_cnt.data, 3)

    def test_periodic_timeouts_report_communication_lost(self):
        transmit = FakeTransmit()
        events = []
        controller = FakeController(transmit, events, request_cls=FakePeriodicRequest)
        controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._destroy, controller)

        for _ in range(3):
            self.assertIsNone(controller.send_sync_request(b'periodic', timeout=1.0))

        types = [event.type for event in events]
        self.assertEqual(types.count(CommunicationEvent.Type.CommunicationLost), 1)
        self.assertEqual(types.count(CommunicationEvent.Type.Timeout), 0)
        self.assertEqual(types.count(CommunicationEvent.Type.Warning), 0)

    def test_recovery_restores_communication(self):
        self.assertIsNone(self.controller.send_sync_request(b'request', timeout=1.0))
        self.assertTrue(self.controller.is_timeout())
        self.assertEqual(self.controller._timeout_cnt.data, 1)

        self.transmit.responses = [b'ok']
        self.assertEqual(self.controller.send_sync_request(b'request', timeout=1.0), b'ok')

        types = [event.type for event in self.events]
        self.assertIn(CommunicationEvent.Type.Restore, types)
        self.assertFalse(self.controller.is_timeout())
        self.assertEqual(self.controller._timeout_cnt.data, 0)

    @staticmethod
    def _destroy(controller: CommunicationController):
        controller.task_disconnect(False)
        controller._tasklet.destroy()


class TCPCommunicationControllerTest(unittest.TestCase):
    def test_flush_honors_timeout_budget(self):
        controller_socket, peer = socket.socketpair()
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='<H')
        transmit.set_timeout(1.0)
        self.addCleanup(peer.close)
        self.addCleanup(transmit.disconnect)

        start = time.perf_counter()
        transmit.flush_with_timeout(0.05)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 0.3)

    def test_socket_pair_roundtrip(self):
        controller_socket, peer = socket.socketpair()
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='<H')
        controller = FakeController(transmit)
        controller.connect(('local', 0), 0.2)
        self.addCleanup(self._cleanup, controller, peer)

        def echo_once():
            header = self._recv_exact(peer, 2)
            size = struct.unpack('<H', header)[0]
            payload = self._recv_exact(peer, size)
            peer.sendall(header + payload)

        server = threading.Thread(target=echo_once)
        server.start()
        self.addCleanup(server.join)

        self.assertEqual(controller.send_sync_request(b'tcp-ok', timeout=1.0), b'tcp-ok')

    @staticmethod
    def _recv_exact(sock, size):
        data = bytes()
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                raise ConnectionError('test peer closed')
            data += chunk
        return data

    @staticmethod
    def _cleanup(controller, peer):
        controller.task_disconnect(False)
        controller._tasklet.destroy()
        peer.close()


class TransmitFlushTest(unittest.TestCase):
    def test_base_transmit_flush_with_timeout_calls_flush(self):
        transmit = FakeTransmit()
        transmit.flush = mock.Mock()

        transmit.flush_with_timeout(0.1)

        transmit.flush.assert_called_once_with()

    def test_tcp_transmits_delegate_flush_budget(self):
        for transmit, budget in ((TCPClientTransmit(), 0.2), (TCPServerTransmit(), 0.3)):
            with self.subTest(transmit=type(transmit).__name__):
                with mock.patch.object(transmit._socket, 'flush') as flush:
                    transmit.flush_with_timeout(budget)
                flush.assert_called_once_with(budget)
                transmit.disconnect()


if __name__ == '__main__':
    unittest.main()
