# -*- coding: utf-8 -*-
import socket
import struct
import selectors
import threading
import time
import typing
import unittest
from unittest import mock

from ..protocol.template import (
    CommunicationController,
    CommunicationControllerConnectError,
    CommunicationEvent,
    CommunicationEventHandle,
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
from ..network.utility import TCPReceiveTimeout, tcp_socket_recv_data, tcp_socket_recv_exact
from ..protocol.switch import SerialPortSwitch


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


class GatedTransmit(FakeTransmit):
    """The first rx call blocks until the gate is released, later calls reply at once"""

    def __init__(self, fail_first: bool = False):
        super().__init__()
        self.gate = threading.Event()
        self.first_entered = threading.Event()
        self.fail_first = fail_first
        self.calls = 0
        self._lock = threading.Lock()

    def rx(self, size: int, timeout: float = 0.0) -> bytes:
        with self._lock:
            self.calls += 1
            call = self.calls
        self.rx_entered.set()
        self.first_entered.set()
        if call == 1:
            self.gate.wait(2.0)
            if self.fail_first:
                raise TransmitException('stale worker read failed')
        return b'ok'


class BufferedTransmit(FakeTransmit):
    """rx replies from a buffer, flush drops the buffered bytes, tx can be gated"""

    def __init__(self):
        super().__init__()
        self.flushed = 0
        self.tx_gate = threading.Event()
        self.tx_gate.set()
        self.tx_entered = threading.Event()

    def flush(self):
        self.flushed += 1
        self.responses.clear()

    def flush_with_timeout(self, timeout: float = None):
        self.flush()

    def tx(self, data: bytes) -> bool:
        self.tx_data.append(data)
        self.tx_entered.set()
        self.tx_gate.wait(2.0)
        return True


class FlushErrorTransmit(FakeTransmit):
    """Section check keeps failing and flushing raises, like a TCP socket closed by the peer"""

    def __init__(self, error: Exception):
        super().__init__()
        self.error = error
        self.responses = [b'bad-response'] * 3

    def flush_with_timeout(self, timeout: float = None):
        raise self.error

    def flush(self):
        raise self.error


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


class WorkerTrackingController(FakeController):
    def __init__(self, *args, **kwargs):
        super(WorkerTrackingController, self).__init__(*args, **kwargs)
        self.worker_starts = []
        self.worker_exits = []

    def thread_comm_with_device(self, worker):
        self.worker_starts.append(worker.id)
        try:
            super(WorkerTrackingController, self).thread_comm_with_device(worker)
        finally:
            self.worker_exits.append(worker.id)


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

    def test_stale_response_discarded_after_timeout(self):
        transmit = BufferedTransmit()
        events = []
        controller = FakeController(transmit, events)
        controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._destroy, controller)

        self.assertIsNone(controller.send_sync_request(b'first', timeout=0.2))
        # The caller returns on cancel, the worker still has to mark the link dirty
        deadline = time.perf_counter() + 1.0
        while not controller._dirty.is_set() and time.perf_counter() < deadline:
            time.sleep(0.01)
        self.assertTrue(controller._dirty.is_set())

        # The late response of the timed out request must not be taken as the next one
        transmit.responses.append(b'late-response')
        self.assertIsNone(controller.send_sync_request(b'second', timeout=0.3))
        self.assertEqual(transmit.responses, [])
        self.assertGreaterEqual(transmit.flushed, 1)

    def test_cancel_between_tx_and_mark_sent_discards_stale_response(self):
        transmit = BufferedTransmit()
        events = []
        controller = FakeController(transmit, events)
        controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._destroy, controller)

        transmit.tx_gate.clear()
        result = []
        requester = threading.Thread(
            target=lambda: result.append(controller.send_sync_request(
                b'cancelled', timeout=0.2, queue_timeout=0.2, request_timeout=0.2
            ))
        )
        requester.start()
        self.assertTrue(transmit.tx_entered.wait(1.0))
        time.sleep(0.3)          # the caller gives up while tx() is still blocked
        transmit.tx_gate.set()
        requester.join(2.0)

        self.assertEqual(result, [None])
        deadline = time.perf_counter() + 1.0
        while not controller._dirty.is_set() and time.perf_counter() < deadline:
            time.sleep(0.01)
        self.assertTrue(controller._dirty.is_set())

        # The frame was really sent, its response must not answer the next request
        transmit.responses.append(b'late-response')
        self.assertIsNone(controller.send_sync_request(b'next', timeout=0.3))
        self.assertEqual(transmit.responses, [])

    def test_cancelled_during_dirty_settle_is_not_sent(self):
        transmit = BufferedTransmit()
        events = []
        controller = FakeController(transmit, events)
        controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._destroy, controller)

        self.assertIsNone(controller.send_sync_request(b'first', timeout=0.2))
        deadline = time.perf_counter() + 1.0
        while not controller._dirty.is_set() and time.perf_counter() < deadline:
            time.sleep(0.01)
        tx_count = len(transmit.tx_data)

        controller.DirtySettleTime = 0.3
        self.assertIsNone(controller.send_sync_request(
            b'second', timeout=0.2, queue_timeout=0.05, request_timeout=0.2
        ))
        time.sleep(0.5)          # let the worker wake up from the dirty settle

        # The request was cancelled while settling, it must not be sent anymore
        self.assertEqual(len(transmit.tx_data), tx_count)

    def test_section_end_reports_periodic_timeout(self):
        transmit = FakeTransmit()
        events = []
        controller = FakeController(transmit, events, request_cls=FakePeriodicRequest)
        controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._destroy, controller)

        self.assertIsNone(controller.send_sync_request(b'periodic', timeout=1.0))

        ends = [e for e in events if e.type == CommunicationEvent.Type.SectionEnd]
        self.assertEqual(len(ends), 1)
        section = ends[-1].data.section
        self.assertEqual(section.request.raw, b'periodic')
        self.assertIsInstance(section.response, TransmitWarning)

    def test_section_end_reports_cancelled_request(self):
        transmit = SlowTimeoutTransmit()
        events = []
        controller = FakeController(transmit, events)
        controller.connect(('fake', 0), 0.1)
        self.addCleanup(self._destroy, controller)

        result = controller.send_sync_request(
            b'request', timeout=0.2, queue_timeout=5.0, request_timeout=0.15
        )

        self.assertIsNone(result)
        # The caller returns on cancel, the worker still has to close its section
        deadline = time.perf_counter() + 1.0
        ends = []
        while not ends and time.perf_counter() < deadline:
            ends = [e for e in events if e.type == CommunicationEvent.Type.SectionEnd]
            time.sleep(0.01)

        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[-1].data.section.request.raw, b'request')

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

    def test_reconnect_does_not_leak_previous_worker(self):
        transmit = GatedTransmit()
        controller = WorkerTrackingController(transmit)
        controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._destroy, controller)

        controller.send_async_request(b'first')
        self.assertTrue(transmit.first_entered.wait(1.0))

        # Reconnect while the old worker is still blocked inside rx
        controller.disconnect()
        self.assertTrue(controller.connect(('fake', 0), 0.05))
        controller.send_async_request(b'second')
        time.sleep(0.1)
        transmit.gate.set()
        self._wait_worker_exit(controller, 1)

        self.assertEqual(controller.worker_starts, [1, 2])
        self.assertIn(1, controller.worker_exits)
        self.assertNotIn(2, controller.worker_exits)
        self.assertTrue(controller.connected)

    def test_stale_worker_exception_keeps_new_connection(self):
        transmit = GatedTransmit(fail_first=True)
        controller = WorkerTrackingController(transmit)
        controller.connect(('fake', 0), 0.05)
        self.addCleanup(self._destroy, controller)

        controller.send_async_request(b'first')
        self.assertTrue(transmit.first_entered.wait(1.0))
        controller.disconnect()
        self.assertTrue(controller.connect(('fake', 0), 0.05))

        result = []
        waiter = threading.Thread(
            target=lambda: result.append(controller.send_sync_request(b'second', timeout=1.0))
        )
        waiter.start()
        transmit.gate.set()
        waiter.join(2.0)
        self._wait_worker_exit(controller, 1)

        self.assertEqual(result, [b'ok'])
        # The stale worker took the exception path, it must not disconnect the
        # connection that was established in the meantime
        self.assertTrue(controller.connected)
        self.assertFalse(controller.is_stopping)
        self.assertIn(1, controller.worker_exits)

    def test_transport_error_does_not_kill_worker(self):
        for error in (OSError(10038, 'operation attempted on a non-socket'),
                      TransmitException('socket closed')):
            with self.subTest(error=type(error).__name__):
                transmit = FlushErrorTransmit(error)
                events = []
                controller = WorkerTrackingController(transmit, events)
                controller.connect(('fake', 0), 0.05)
                self.addCleanup(self._destroy, controller)

                self.assertIsNone(controller.send_sync_request(b'request', timeout=1.0))

                deadline = time.perf_counter() + 1.0
                while not controller.is_stopping and time.perf_counter() < deadline:
                    time.sleep(0.01)

                # The worker reported the failure and dropped the connection instead
                # of dying with an uncaught exception
                self.assertTrue(controller.is_stopping)
                self.assertIn(CommunicationEvent.Type.Exception, [e.type for e in events])
                self._wait_worker_exit(controller, 1)
                self.assertIn(1, controller.worker_exits)

                transmit.responses = [b'ok']
                self.assertTrue(controller.connect(('fake', 0), 0.05))
                self.assertEqual(controller.send_sync_request(b'again', timeout=1.0), b'ok')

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

    def test_periodic_recovery_emits_restore_once(self):
        for timeout_count in (1, 3):
            with self.subTest(timeout_count=timeout_count):
                transmit = FakeTransmit()
                events = []
                controller = FakeController(transmit, events, request_cls=FakePeriodicRequest)
                controller.connect(('fake', 0), 0.05)
                self.addCleanup(self._destroy, controller)

                for _ in range(timeout_count):
                    self.assertIsNone(controller.send_sync_request(b'periodic', timeout=1.0))

                transmit.responses = [b'ok', b'ok']
                self.assertEqual(controller.send_sync_request(b'periodic', timeout=1.0), b'ok')
                self.assertEqual(controller.send_sync_request(b'periodic', timeout=1.0), b'ok')

                types = [event.type for event in events]
                self.assertEqual(types.count(CommunicationEvent.Type.Restore), 1)
                self.assertEqual(
                    types.count(CommunicationEvent.Type.CommunicationLost), int(timeout_count == 3)
                )
                self.assertFalse(controller.is_timeout())
                self.assertEqual(controller._timeout_cnt.data, 0)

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

    @staticmethod
    def _wait_worker_exit(controller: WorkerTrackingController, worker_id: int, timeout: float = 2.0):
        deadline = time.perf_counter() + timeout
        while worker_id not in controller.worker_exits and time.perf_counter() < deadline:
            time.sleep(0.01)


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

    def test_closed_socket_raises_transmit_exception(self):
        controller_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='<H')
        transmit.connect(('local', 0), 0.1)
        transmit.disconnect()

        # A peer close leads rx() to disconnect the socket, following flush/rx must
        # surface a transmit error instead of an uncaught OSError
        with self.assertRaises(TransmitException):
            transmit.flush_with_timeout(0.05)
        with self.assertRaises(TransmitException):
            transmit.rx(0)

    def test_timeout_before_input_keeps_connection_open(self):
        controller_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='<H')
        transmit.connect(('local', 0), 0.2)
        self.addCleanup(transmit.disconnect)

        with self.assertRaises(TransmitWarning) as context:
            transmit.rx(0, timeout=0.02)

        self.assertTrue(context.exception.is_timeout())
        self.assertTrue(transmit.connected)
        self.assertGreaterEqual(controller_socket.fileno(), 0)
        self.assertEqual(controller_socket.gettimeout(), 0.2)

    def test_incomplete_frame_timeout_closes_connection(self):
        frames = {
            'partial header': b'\x04',
            'header without payload': struct.pack('<H', 4),
            'partial payload': struct.pack('<H', 4) + b'ab',
        }
        for name, frame in frames.items():
            with self.subTest(name=name):
                controller_socket, peer = socket.socketpair()
                self.addCleanup(peer.close)
                transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='<H')
                transmit.connect(('local', 0), 0.2)
                self.addCleanup(transmit.disconnect)
                peer.sendall(frame)

                with self.assertRaises(TransmitException):
                    transmit.rx(0, timeout=0.02)

                self.assertFalse(transmit.connected)
                self.assertEqual(controller_socket.fileno(), -1)

    def test_invalid_frame_length_closes_connection(self):
        controller_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='<H')
        transmit.connect(('local', 0), 0.2)
        transmit.MAX_FRAME_LENGTH = 4
        self.addCleanup(transmit.disconnect)
        peer.sendall(struct.pack('<H', 5) + b'abcde' + struct.pack('<H', 2) + b'ok')

        with self.assertRaises(TransmitException):
            transmit.rx(0)

        self.assertFalse(transmit.connected)
        self.assertEqual(controller_socket.fileno(), -1)

    def test_caller_size_does_not_limit_framed_length(self):
        controller_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='<H')
        transmit.connect(('local', 0), 0.2)
        self.addCleanup(transmit.disconnect)
        peer.sendall(struct.pack('<H', 5) + b'abcde')

        self.assertEqual(transmit.rx(4), b'abcde')
        self.assertTrue(transmit.connected)

    def test_switch_removes_client_after_fatal_receive(self):
        controller_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='<H')
        transmit.connect(('local', 0), 0.2)
        transmit.MAX_FRAME_LENGTH = 4
        self.addCleanup(transmit.disconnect)

        switch = SerialPortSwitch.__new__(SerialPortSwitch)
        switch._selector = selectors.DefaultSelector()
        switch._client_list = [transmit]
        switch._selector.register(controller_socket, selectors.EVENT_READ, data=0)
        self.addCleanup(switch._selector.close)
        peer.sendall(struct.pack('<H', 5))

        switch.relay(transmit, 0)

        self.assertEqual(switch._client_list, [])
        self.assertFalse(switch._selector.get_map())
        self.assertEqual(controller_socket.fileno(), -1)

    def test_switch_keeps_client_after_zero_length_frame(self):
        controller_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='<H')
        transmit.connect(('local', 0), 0.2)
        self.addCleanup(transmit.disconnect)

        switch = SerialPortSwitch.__new__(SerialPortSwitch)
        switch._selector = selectors.DefaultSelector()
        switch._client_list = [transmit]
        switch._selector.register(controller_socket, selectors.EVENT_READ, data=0)
        self.addCleanup(switch._selector.close)
        peer.sendall(struct.pack('<H', 0))

        switch.relay(transmit, 0)

        self.assertEqual(switch._client_list, [transmit])
        self.assertTrue(switch._selector.get_map())
        self.assertTrue(transmit.connected)

    def test_fragmented_frame_within_deadline(self):
        controller_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='<H')
        transmit.connect(('local', 0), 0.2)
        self.addCleanup(transmit.disconnect)
        frame = struct.pack('<H', 4) + b'data'

        def send_fragments():
            peer.sendall(frame[:1])
            time.sleep(0.01)
            peer.sendall(frame[1:3])
            time.sleep(0.01)
            peer.sendall(frame[3:])

        sender = threading.Thread(target=send_fragments)
        sender.start()
        self.addCleanup(sender.join)

        self.assertEqual(transmit.rx(0, timeout=0.2), b'data')
        self.assertTrue(transmit.connected)

    def test_utility_header_read_honors_deadline(self):
        receiver, peer = socket.socketpair()
        self.addCleanup(peer.close)
        self.addCleanup(receiver.close)
        receiver.settimeout(1.0)

        start = time.perf_counter()
        with self.assertRaises(socket.timeout):
            tcp_socket_recv_data(receiver, 0, '<H', deadline=start + 0.02)

        self.assertLess(time.perf_counter() - start, 0.2)

    def test_buffered_frame_not_dropped_when_deadline_expires_after_header(self):
        # Full frame is already in the receive buffer, but reading the header pushed
        # past the deadline: payload must still be drained non-blocking
        receiver, peer = socket.socketpair()
        self.addCleanup(peer.close)
        self.addCleanup(receiver.close)
        transmit = TCPSocketTransmit(receiver, ('local', 0), length_fmt='<H')
        transmit.connect(('local', 0), 0.2)
        self.addCleanup(transmit.disconnect)
        peer.sendall(struct.pack('<H', 4) + b'data')

        class SlowHeaderSocket(object):
            def __init__(self, sock):
                self._sock = sock
                self._calls = 0

            def __getattr__(self, name):
                return getattr(self._sock, name)

            def settimeout(self, value):
                self._sock.settimeout(value)

            def recv(self, size):
                self._calls += 1
                data = self._sock.recv(size)
                if self._calls == 1:
                    time.sleep(0.03)
                return data

        transmit._socket = SlowHeaderSocket(receiver)
        self.assertEqual(transmit.rx(0, timeout=0.02), b'data')
        self.assertTrue(transmit.connected)

    def test_expired_deadline_without_buffered_data_raises_timeout_without_blocking(self):
        receiver, peer = socket.socketpair()
        self.addCleanup(peer.close)
        self.addCleanup(receiver.close)
        receiver.settimeout(1.0)

        start = time.perf_counter()
        with self.assertRaises(TCPReceiveTimeout) as ctx:
            tcp_socket_recv_exact(receiver, 4, deadline=start - 0.01)

        self.assertEqual(ctx.exception.received_size, 0)
        self.assertLess(time.perf_counter() - start, 0.2)
        self.assertEqual(receiver.gettimeout(), 1.0)

    def test_raw_stream_partial_timeout_returns_received_data(self):
        controller_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='')
        transmit.connect(('local', 0), 0.2)
        self.addCleanup(transmit.disconnect)
        peer.sendall(b'abc')

        self.assertEqual(transmit.rx(10, timeout=0.05), b'abc')
        self.assertTrue(transmit.connected)

        peer.sendall(b'defghij')
        self.assertEqual(transmit.rx(7, timeout=0.2), b'defghij')
        self.assertTrue(transmit.connected)

    def test_raw_stream_timeout_keeps_connection_open(self):
        controller_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='')
        transmit.connect(('local', 0), 0.2)
        self.addCleanup(transmit.disconnect)

        with self.assertRaises(TransmitWarning) as context:
            transmit.rx(10, timeout=0.05)

        self.assertTrue(context.exception.is_timeout())
        self.assertTrue(transmit.connected)
        self.assertGreaterEqual(controller_socket.fileno(), 0)
        self.assertEqual(controller_socket.gettimeout(), 0.2)

        peer.sendall(b'ok')
        self.assertEqual(transmit.rx(2, timeout=0.2), b'ok')

    def test_raw_stream_peer_close_closes_transport(self):
        controller_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='')
        transmit.connect(('local', 0), 0.2)
        self.addCleanup(transmit.disconnect)
        peer.close()

        with self.assertRaises(TransmitException):
            transmit.rx(10, timeout=0.2)

        self.assertFalse(transmit.connected)
        self.assertEqual(controller_socket.fileno(), -1)

    def test_switch_handle_times_out_silent_client(self):
        controller_socket, peer = socket.socketpair()
        self.addCleanup(peer.close)
        transmit = TCPSocketTransmit(controller_socket, ('local', 0), length_fmt='>L')
        transmit.connect(('local', 0), 0.05)
        self.addCleanup(transmit.disconnect)

        switch = SerialPortSwitch.__new__(SerialPortSwitch)
        switch._selector = selectors.DefaultSelector()
        switch._client_list = []
        self.addCleanup(switch._selector.close)

        switch.handle(transmit)

        self.assertFalse(transmit.connected)
        self.assertEqual(controller_socket.fileno(), -1)
        self.assertEqual(switch._client_list, [])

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


class CommunicationEventHandleTest(unittest.TestCase):
    def test_connection_lost_event(self):
        event = CommunicationEvent.connection_lost('no response')
        self.assertEqual(event.type, CommunicationEvent.Type.CommunicationLost)
        self.assertEqual(event.data, 'no response')

    def test_handle_receives_communication_lost(self):
        received = []

        class Handler(CommunicationEventHandle):
            def handleCommEventLogging(self, msg): pass
            def handleCommEventTimeout(self, exp): pass
            def handleCommEventRestore(self, arg): pass
            def handleCommEventException(self, exp): pass
            def handleCommEventConnected(self, arg): pass
            def handleCommEventDisconnected(self, exp): pass

            def handleCommEventCommunicationLost(self, msg):
                received.append(msg)

        Handler()(CommunicationEvent.connection_lost('lost'))
        self.assertEqual(received, ['lost'])

    def test_handle_without_communication_lost_stays_compatible(self):
        class Handler(CommunicationEventHandle):
            def handleCommEventLogging(self, msg): pass
            def handleCommEventTimeout(self, exp): pass
            def handleCommEventRestore(self, arg): pass
            def handleCommEventException(self, exp): pass
            def handleCommEventConnected(self, arg): pass
            def handleCommEventDisconnected(self, exp): pass

        # A subclass written before CommunicationLost existed stays instantiable
        handler = Handler()
        handler(CommunicationEvent.connection_lost('lost'))


if __name__ == '__main__':
    unittest.main()
