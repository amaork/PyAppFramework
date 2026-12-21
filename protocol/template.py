# -*- coding: utf-8 -*-
import abc
import time
import queue
import typing
import logging
import traceback
import threading
import contextlib
import collections
from ..core.timer import Tasklet, Task
from ..misc.settings import UiLogMessage
from ..misc.debug import get_debug_timestamp
from ..core.datatype import CustomEvent, enum_property, DynamicObject
from .transmit import Transmit, TransmitException, TransmitWarning, TCPClientTransmit
from ..core.threading import ThreadSafeBool, ThreadSafeInteger, ThreadConditionWrap, ThreadLockAndDataWrap

__all__ = ['CommunicationEvent', 'CommunicationEventHandle',
           'CommunicationController', 'CommunicationControllerConnectError',
           'CommunicationObject', 'CommunicationObjectDecodeError', 'CommunicationSection']

CommunicationSection = collections.namedtuple('CommunicationSection', 'request response')
# One communication worker: its connection generation and its own stop event
WorkerContext = collections.namedtuple('WorkerContext', 'id stop_event')


class CommunicationEvent(CustomEvent):
    Type = collections.namedtuple(
        'Type', 'Timeout Restore Warning Exception Logging '
                'Connected Disconnected SectionStart SectionEnd Customize StateChanged AckError CommunicationLost'
    )(*('timeout', 'restore', 'warning', 'exception', 'logging',
        'connect', 'disconnected', 'ss', 'se', 'customize', 'state_changed', 'ack_error', 'communication_lost'))

    type = enum_property('type', Type)

    def __init__(self, type_: Type, data: typing.Any = '', source: typing.Any = None):
        kwargs = dict(type=type_, data=data, source=source)
        super(CommunicationEvent, self).__init__(**kwargs)

    @classmethod
    def info(cls, msg: str, color: str = ''):
        return cls(cls.Type.Logging, data=UiLogMessage.genDefaultInfoMessage(msg, color))

    @classmethod
    def warn(cls, msg: str, color: str = ''):
        return cls(cls.Type.Logging, data=UiLogMessage.genDefaultWarnMessage(msg, color))

    @classmethod
    def debug(cls, msg: str, color: str = ''):
        return cls(cls.Type.Logging, data=UiLogMessage.genDefaultDebugMessage(msg, color))

    @classmethod
    def error(cls, msg: str, color: str = ''):
        return cls(cls.Type.Logging, data=UiLogMessage.genDefaultErrorMessage(msg, color))

    @classmethod
    def exception(cls, msg: str):
        return cls(cls.Type.Exception, data=msg)

    @classmethod
    def section_end(cls, sid: int, section: CommunicationSection):
        return cls(cls.Type.SectionEnd, data=DynamicObject(sid=sid, section=section))

    @classmethod
    def section_start(cls, sid: int):
        return cls(cls.Type.SectionStart, data=sid)

    @classmethod
    def connected(cls, address: Transmit.Address, timeout: float):
        return cls(cls.Type.Connected, source=address, data=DynamicObject(timeout=timeout))

    @classmethod
    def disconnected(cls, desc: str):
        return cls(cls.Type.Disconnected, data=desc)

    @classmethod
    def connection_lost(cls, msg: str):
        return cls(cls.Type.CommunicationLost, data=msg)

    @classmethod
    def state_changed(cls, state: typing.Any):
        return cls(cls.Type.StateChanged, data=state)

    @classmethod
    def ack_error(cls, err: typing.Any, request: typing.Any):
        return cls(cls.Type.AckError, data=err, source=request)


class CommunicationEventHandle(abc.ABC):
    def __call__(self, event: CommunicationEvent):
        handle = {
            CommunicationEvent.Type.Logging: self.handleCommEventLogging,
            CommunicationEvent.Type.Timeout: self.handleCommEventTimeout,
            CommunicationEvent.Type.Restore: self.handleCommEventRestore,
            CommunicationEvent.Type.Exception: self.handleCommEventException,
            CommunicationEvent.Type.Connected: self.handleCommEventConnected,
            CommunicationEvent.Type.Disconnected: self.handleCommEventDisconnected,
            CommunicationEvent.Type.CommunicationLost: self.handleCommEventCommunicationLost
        }.get(event.type)

        if callable(handle):
            handle(event.data)
        else:
            print(f'Unregistered type: {event.type}')

    @abc.abstractmethod
    def handleCommEventLogging(self, msg: UiLogMessage):
        pass

    @abc.abstractmethod
    def handleCommEventTimeout(self, exp: Exception):
        pass

    @abc.abstractmethod
    def handleCommEventRestore(self, arg: typing.Any):
        pass

    @abc.abstractmethod
    def handleCommEventException(self, exp: Exception):
        pass

    @abc.abstractmethod
    def handleCommEventConnected(self, arg: typing.Any):
        pass

    @abc.abstractmethod
    def handleCommEventDisconnected(self, exp: Exception):
        pass

    def handleCommEventCommunicationLost(self, msg: str):
        """Optional hook: a default no-op keeps subclasses written before it existed working"""
        pass


class CommunicationObject(abc.ABC):
    State = collections.namedtuple('State', 'Queued Active Completed Cancelled')(*range(4))

    def __init__(self, msg: typing.Any):
        self.raw = msg
        self._cond = ThreadConditionWrap()
        self._state_cond = threading.Condition()
        self._state = self.State.Queued
        self._sent = threading.Event()
        self._sent_at = None
        self._queue_deadline = None
        self._request_deadline = None
        self._request_timeout = None

    def is_periodic(self) -> bool:
        return False

    def set_response(self, response):
        with self._state_cond:
            if self._state in (self.State.Completed, self.State.Cancelled):
                return
            self._cond.finished(response)
            self._state = self.State.Completed
            self._sent.set()

    def fail(self):
        """Finish without a response after the controller exhausts its attempts"""
        with self._state_cond:
            if self._state in (self.State.Completed, self.State.Cancelled):
                return
            self._cond.finished(None)
            self._state = self.State.Completed
            self._sent.set()

    def configure_timeout(self, timeout: float, queue_timeout: typing.Optional[float] = None,
                          request_timeout: typing.Optional[float] = None):
        """Configure an overall legacy timeout or separate queue/request timeouts"""
        with self._state_cond:
            now = time.perf_counter()
            self._request_timeout = request_timeout
            self._queue_deadline = now + (timeout if queue_timeout is None else queue_timeout)
            if request_timeout is None:
                self._request_deadline = self._queue_deadline
            else:
                self._request_deadline = None if self._sent_at is None else self._sent_at + request_timeout

    def mark_sent(self) -> bool:
        """Mark the first real send; retries never restart the request deadline"""
        with self._state_cond:
            if self._state in (self.State.Completed, self.State.Cancelled):
                return False
            now = time.perf_counter()
            if self._sent_at is None:
                self._sent_at = now
                if self._request_timeout is not None:
                    self._request_deadline = now + self._request_timeout
            self._state = self.State.Active
            self._sent.set()
            return True

    def cancel(self):
        """Caller gave up waiting, the controller should not send/retry this request anymore"""
        with self._state_cond:
            if self._state in (self.State.Completed, self.State.Cancelled):
                return
            self._cond.finished(None)
            self._state = self.State.Cancelled
            self._sent.set()

    def is_cancelled(self) -> bool:
        with self._state_cond:
            return self._state == self.State.Cancelled

    def is_completed(self) -> bool:
        with self._state_cond:
            return self._state == self.State.Completed

    def remaining_time(self) -> typing.Optional[float]:
        with self._state_cond:
            if self._state in (self.State.Completed, self.State.Cancelled):
                return 0.0
            deadline = self._request_deadline if self._state == self.State.Active else self._queue_deadline
            if deadline is None:
                return None
            return max(0.0, deadline - time.perf_counter())

    def wait_response(self, timeout: typing.Optional[float] = None,
                      queue_timeout: typing.Optional[float] = None,
                      request_timeout: typing.Optional[float] = None):
        if timeout is not None:
            self.configure_timeout(timeout, queue_timeout, request_timeout)

        if self.is_completed():
            return self._cond.wait(0.0)
        if self.is_cancelled():
            return None

        queue_remain = self.remaining_time()
        if not self._sent.wait(queue_remain):
            self.cancel()
            return None

        if self.is_cancelled():
            return None
        if self.is_completed():
            return self._cond.wait(0.0)

        response = self._cond.wait(self.remaining_time())
        if response is None and not self.is_completed():
            self.cancel()
        return response

    @abc.abstractmethod
    def to_bytes(self) -> bytes:
        """Get binary data from obj"""
        pass

    @classmethod
    @abc.abstractmethod
    def from_bytes(cls, obj, data: bytes):
        """Get object from bytes"""
        pass


class CommunicationControllerConnectError(Exception):
    pass


class CommunicationObjectDecodeError(Exception):
    pass


class CommunicationController(abc.ABC):
    MsgPriority = collections.namedtuple('MsgPriority', 'High Middle Low')(*range(3))
    # A failed or cancelled request leaves its response in flight: settle a moment and
    # drop the input before the next request, otherwise it is taken as the next response
    DirtySettleTime = 0.03
    FlushTimeout = 0.05

    def __init__(self,
                 event_cls,
                 request_cls,
                 response_cls,
                 transmit: Transmit,
                 response_max_length: int,
                 fetch_state_period: float,
                 event_callback: typing.Callable[[CommunicationEvent], None],
                 print_ts: bool = False, retry: int = 3, tasklet_interval: float = 0.05, debug_mode: bool = False):
        if not isinstance(transmit, Transmit):
            raise TypeError(f"'transmit' must be a instance of {Transmit.__name__}")

        if not issubclass(event_cls, CommunicationEvent):
            raise TypeError(f"'event_cls' must be a subclass of {CommunicationEvent.__name__}")

        if not issubclass(request_cls, CommunicationObject):
            raise TypeError(f"'request_cls' must be a subclass of {CommunicationObject.__name__}")

        if not issubclass(response_cls, CommunicationObject):
            raise TypeError(f"'response_cls' must be a subclass of {CommunicationObject.__name__}")

        if not callable(event_callback):
            raise TypeError("'event_callback must be callable'")

        self._transmit = transmit
        self._print_ts = print_ts
        self._retry_times = retry
        self._enable_sim = False
        self._queue = queue.PriorityQueue()
        self._timeout = ThreadSafeBool(False)
        self._timeout_cnt = ThreadSafeInteger(0)
        self._timeout_notified = ThreadSafeBool(False)
        self._section_seq = ThreadSafeInteger(0)
        self._latest_section = CommunicationSection(None, None)
        self._active_request = None
        self._disconnect_task_id = None
        # Worker isolation: every connection gets its own stop event and a worker id,
        # a worker started before a reconnect must never touch the new connection
        self._worker_id = ThreadSafeInteger(0)
        self._stop_event = None
        self._worker_thread = None
        # The last request finished without consuming its response (timeout/cancel)
        self._dirty = ThreadSafeBool(False)

        self._cur_state = ThreadLockAndDataWrap(None)
        self._prev_state = ThreadLockAndDataWrap(None)
        self._fetch_state_period = fetch_state_period
        self._tasklet = Tasklet(schedule_interval=tasklet_interval, name=self.__class__.__name__)
        self._fetch_state_tid = self._tasklet.add_task(Task(self.task_fetch_state, fetch_state_period, True))

        self._event_cls = event_cls
        self._request_cls = request_cls
        self._response_cls = response_cls
        self._event_callback = event_callback
        self._response_max_length = response_max_length
        self._catch_exception = (TransmitException,) if debug_mode else (AttributeError, TransmitException)

    def __del__(self):
        self.disconnect()

    @property
    def name(self) -> str:
        return type(self).__name__

    @property
    def connected(self) -> bool:
        return self._transmit.connected

    @property
    def server(self) -> Transmit.Address:
        return self._transmit.server if isinstance(self._transmit, TCPClientTransmit) else self.address

    @property
    def address(self) -> Transmit.Address:
        return self._transmit.address

    @property
    def timeout(self) -> float:
        return self._transmit.timeout

    @timeout.setter
    def timeout(self, timeout: float):
        self._transmit.set_timeout(timeout)

    def is_timeout(self) -> bool:
        return self._timeout.is_set()

    @property
    def is_stopping(self) -> bool:
        """The current connection has been asked to stop, no new request is accepted"""
        return self._stop_event is not None and self._stop_event.is_set()

    def is_comm_idle(self, remain: int = 1) -> bool:
        return self._queue.qsize() <= remain

    def wait_comm_idle(self, interval: float = 0.01, remain: int = 1,
                       condition: typing.Callable[[], bool] = lambda: True) -> bool:
        """Wait communication idle

        :param interval: wait interval
        :param remain: comm queue remain request count
        :param condition: if condition is not fulfilled return false
        :return: condition not fulfilled return false, otherwise return true
        """
        while not self.is_comm_idle(remain=remain):
            if not condition():
                return False
            time.sleep(interval)

        return condition()

    def pause_fetch_state(self, pause: bool):
        if pause:
            self._tasklet.pause_task(self._fetch_state_tid.id)
        else:
            self._tasklet.resume_task(self._fetch_state_tid.id)

    def disconnect(self, send_event: bool = False):
        if self._stop_event is not None:
            self._stop_event.set()
        self.pause_fetch_state(True)
        self._cancel_pending_requests()

        self._cur_state.assign(None)
        self._prev_state.assign(None)

        # One pending disconnect is enough, a second task would tear down a
        # connection re-established in the meantime
        if self._disconnect_task_id is not None:
            return

        tid = self._tasklet.add_task(Task(self.task_disconnect, args=(send_event,), timeout=self._fetch_state_period))
        self._disconnect_task_id = tid.id

    def _cancel_pending_requests(self):
        active = self._active_request
        if active is not None:
            active.cancel()

        while True:
            try:
                _, request = self._queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(request, CommunicationObject):
                request.cancel()

        # Catch a request dequeued while the queue was being drained
        active = self._active_request
        if active is not None:
            active.cancel()

    def reset_section(self, sid: int = 0):
        self._section_seq.assign(sid)

    def connect(self, address: Transmit.Address, timeout: float, enable_sim: bool = False) -> bool:
        # A disconnect is completed asynchronously: finish it before connecting again,
        # otherwise the pending task would tear down the new connection later
        old_worker = self._worker_thread
        if self._disconnect_task_id is not None:
            self._tasklet.del_task(self._disconnect_task_id)
            self._disconnect_task_id = None
            self.task_disconnect(False)
        elif old_worker is not None or self._stop_event is not None:
            if self._transmit.connected:
                self.task_disconnect(False)
            else:
                if self._stop_event is not None:
                    self._stop_event.set()
                self._cancel_pending_requests()

        if old_worker is not None and old_worker is not threading.current_thread():
            # Wait briefly for a worker that is between checks to exit. A worker still
            # blocked in old I/O holds its own pinned socket/port and leaves on return.
            old_worker.join(timeout=min(max(self.timeout, 0.05), 0.2))
        self._worker_thread = None

        try:
            self._enable_sim = enable_sim
            self._transmit.connect(address, timeout)
        except Exception as e:
            raise CommunicationControllerConnectError(e)
        else:
            self._timeout.clear()
            self._timeout_cnt.reset()
            self._timeout_notified.clear()
            self._section_seq.reset()
            # New connection: new worker id and a fresh stop event, the worker of a
            # previous connection keeps its already set stop event and exits
            worker = WorkerContext(self._worker_id.increase(), threading.Event())
            self._stop_event = worker.stop_event
            self._dirty.clear()
            thread = threading.Thread(target=self.thread_comm_with_device, args=(worker,), daemon=True)
            self._worker_thread = thread
            thread.start()
            self._connect_callback()
            self.pause_fetch_state(False)
            self.info_msg(f'Connected: {address}, timeout:{timeout}')
            self.send_event(self._event_cls.connected(address, timeout))
            return True

    def info_msg(self, msg: str):
        self.send_event(self._event_cls.info(self._format_log(msg), self._log_color(logging.INFO)))

    def warn_msg(self, msg: str):
        self.send_event(self._event_cls.warn(self._format_log(msg), self._log_color(logging.WARN)))

    def error_msg(self, msg: str):
        self.send_event(self._event_cls.error(self._format_log(msg), self._log_color(logging.ERROR)))

    def debug_msg(self, msg: str):
        self.send_event(self._event_cls.debug(self._format_log(msg), self._log_color(logging.DEBUG)))

    def log_msg_by_request(self, request: CommunicationObject, msg: str):
        if request.is_periodic():
            self.debug_msg(msg)
        else:
            self.info_msg(msg)

    def task_fetch_state(self, task: Task):
        if not self.connected:
            return

        if not self.is_comm_idle():
            return

        self._fetch_state(task)

    def task_disconnect(self, send_event: bool):
        self._disconnect_task_id = None
        if self._stop_event is not None:
            self._stop_event.set()
        self._cancel_pending_requests()
        self._transmit.disconnect()
        self._disconnect_callback()

        if send_event:
            self.send_event(self._event_cls.disconnected('active disconnect'))

    def update_state(self, state: typing.Any) -> bool:
        """Update state if state changed, return true"""
        self._prev_state.assign(self._cur_state.data)
        self._cur_state.assign(state)
        if self._prev_state.equal(state):
            return False

        self.send_event(CommunicationEvent.state_changed(state))
        return True

    def send_event(self, event: CommunicationEvent):
        if callable(self._event_callback):
            self._event_callback(event)

    def send_async_request(self, request: typing.Any, pr: typing.Optional[int] = None) -> bool:
        """Send request do not wait response"""
        return self.send_request_wrap(self._request_cls(request), pr)

    def send_sync_request(self, request: typing.Any, timeout: float = 0.0, pr: typing.Optional[int] = None,
                          *, queue_timeout: typing.Optional[float] = None,
                          request_timeout: typing.Optional[float] = None):
        """Send request and wait response.

        By default ``timeout`` remains the overall timeout used by old callers.
        Passing ``request_timeout`` enables separate queue and request deadlines.
        """
        if queue_timeout is not None and request_timeout is None:
            raise ValueError('request_timeout is required when queue_timeout is specified')

        timeout = timeout or self.timeout
        wrap = self._request_cls(request)
        wrap.configure_timeout(timeout, queue_timeout, request_timeout)
        return wrap.wait_response() if self.send_request_wrap(wrap, pr) else None

    def send_request_wrap(self, request: CommunicationObject, priority: typing.Optional[int] = None) -> bool:
        if not self._transmit.connected or self.is_stopping:
            return False

        if not isinstance(request, CommunicationObject):
            return False

        try:
            priority = time.perf_counter() if priority is None else priority
            self._queue.put((priority, request))
        except (queue.Full, TypeError) as e:
            self.error_msg(f'Send request exception: {e}')
            return False
        else:
            return True

    def _format_log(self, msg: str) -> str:
        return f'{get_debug_timestamp()} {msg}' if self._print_ts else msg

    # noinspection PyMethodMayBeStatic
    # noinspection PyUnusedLocal
    def _log_color(self, level: int) -> str:
        return ''

    def _connect_callback(self):
        pass

    def _disconnect_callback(self):
        pass

    @abc.abstractmethod
    def _fetch_state(self, task: Task):
        """Fetch state"""
        pass

    @abc.abstractmethod
    def _simulate_handle(self, request: CommunicationObject) -> bool:
        """Simulator device communication, return true means already handle"""
        pass

    @abc.abstractmethod
    def _response_handle(self, request: CommunicationObject, response: CommunicationObject):
        """Handle device returned response"""
        pass

    @abc.abstractmethod
    def _section_check(self, request: CommunicationObject, response: CommunicationObject, cost_time: float) -> bool:
        """Check if section is valid"""
        pass

    @contextlib.contextmanager
    def section(self, request: CommunicationObject):
        self.send_event(self._event_cls.section_start(self._section_seq.data))
        self.log_msg_by_request(request, f'[Section: {self._section_seq.data: 07d}]')
        # A cancelled request may never record an outcome, bind the section to it anyway
        self._latest_section = CommunicationSection(request, None)

        try:
            yield
        except Exception as e:
            # Exception CommunicationSection.response filled with exception
            self._latest_section = CommunicationSection(request, e)
            raise e
        finally:
            section = self._latest_section
            if section.request is not request:
                section = CommunicationSection(request, None)
            self.send_event(self._event_cls.section_end(self._section_seq.data, section))
            self.log_msg_by_request(request, '>>>\r\n')
            self._section_seq.increase()

    def _worker_active(self, worker: WorkerContext) -> bool:
        """The worker still owns the active connection"""
        return not worker.stop_event.is_set() and self._worker_id.data == worker.id

    def _request_can_continue(self, request: CommunicationObject, worker: WorkerContext) -> bool:
        # A worker from a previous connection must not touch the new connection
        if not self._worker_active(worker):
            return False
        if request.is_cancelled() or request.is_completed():
            return False
        remaining = request.remaining_time()
        if remaining is not None and remaining <= 0.0:
            request.cancel()
            return False
        return True

    def _receive_response(self, request: CommunicationObject) -> bytes:
        remaining = request.remaining_time()
        if remaining is None:
            return self._transmit.rx(self._response_max_length)
        if remaining <= 0.0:
            request.cancel()
            raise TransmitWarning('Receive data timeout!')
        return self._transmit.rx(self._response_max_length, timeout=min(self.timeout, remaining))

    # noinspection PyMethodMayBeStatic
    def _retry_wait(self, request: CommunicationObject, retry: int):
        delay = retry * 0.3
        remaining = request.remaining_time()
        if remaining is not None:
            delay = min(delay, remaining)
        if delay > 0.0:
            time.sleep(delay)

    def _flush_request(self, request: CommunicationObject, budget: typing.Optional[float] = None):
        if budget is None:
            remaining = request.remaining_time()
            if remaining is not None and remaining <= 0.0:
                request.cancel()
                return
            budget = remaining
        self._transmit.flush_with_timeout(budget)

    def _prepare_transmit(self, request: CommunicationObject, worker: WorkerContext) -> bool:
        """Drop the stale response of a failed or cancelled request before sending"""
        if not self._worker_active(worker):
            return False
        if not self._dirty.is_set():
            return True

        # Give the late response of the previous request time to arrive, then discard
        # whatever is already in the input buffer
        time.sleep(self.DirtySettleTime)
        if not self._worker_active(worker):
            return False
        self._dirty.clear()
        self._flush_request(request, self.FlushTimeout)
        # The request may have been cancelled while settling: do not send it
        return self._request_can_continue(request, worker)

    def _handle_request(self, request: CommunicationObject, worker: WorkerContext):
        if not self._request_can_continue(request, worker):
            # Complete it so the caller is not blocked until its own deadline
            request.fail()
            return

        if self._enable_sim and self._simulate_handle(request):
            request.mark_sent()
            request.set_response(None)
            return

        retry = 0
        sent = responded = False
        max_retry_times = 1 if request.is_periodic() else self._retry_times
        with self.section(request):
            while retry < max_retry_times and self._request_can_continue(request, worker):
                try:
                    # Drop the stale response of a previous failed request first
                    if not self._prepare_transmit(request, worker):
                        break

                    # Send request
                    start_time = time.perf_counter()
                    self._transmit.tx(request.to_bytes())
                    sent = True
                    if not request.mark_sent():
                        break

                    self.log_msg_by_request(request, f'TX {"=" * 16}>: {request}')
                    if not self._worker_active(worker):
                        break

                    # Receive response, bounded by both I/O and request deadlines
                    data = self._receive_response(request)
                    cost_time = time.perf_counter() - start_time

                    # The connection may have been re-established while waiting, the
                    # response then may belong to the new connection: drop it
                    if not self._worker_active(worker):
                        break

                    # Decode and check response
                    try:
                        response = self._response_cls.from_bytes(request, data)
                    except CommunicationObjectDecodeError as e:
                        retry += 1
                        raw = ' '.join([f'{x:02X}' for x in data])
                        self.error_msg(f'Decode {request} response error: {e}, (Raw: {raw})')
                        self._latest_section = CommunicationSection(request, e)
                        if retry < max_retry_times and self._request_can_continue(request, worker):
                            self._flush_request(request)
                            continue
                        break

                    self.log_msg_by_request(request, f'RX <{"=" * 16}: {response}')
                    if not self._section_check(request, response, cost_time):
                        retry += 1
                        self.error_msg(f'Section check failed: {request!r} {response!r}')
                        self._latest_section = CommunicationSection(request, response)
                        if retry < max_retry_times and self._request_can_continue(request, worker):
                            self._flush_request(request)
                            continue

                        self.send_event(self._event_cls(
                            type_=CommunicationEvent.Type.Warning, data=f'Invalid response: {response}'
                        ))
                        break

                    # Communication restored
                    self._timeout.clear()
                    self._timeout_cnt.reset()
                    if self._timeout_notified.is_set():
                        self._timeout_notified.clear()
                        self.send_event(self._event_cls(type_=CommunicationEvent.Type.Restore))

                    self._response_handle(request, response)
                    responded = True
                    # Complete the request even when the handler only emits events
                    # (get_temp/get_version/settings write); no-op if already completed
                    request.set_response(None)
                    self._latest_section = CommunicationSection(request, response)
                    break
                except TransmitWarning as e:
                    retry += 1
                    is_timeout = e.is_timeout()
                    is_periodic = request.is_periodic()

                    # Count once per request on the first failed attempt: the
                    # caller may give up (cancel) before the retry budget is
                    # exhausted. Periodic polling is counted too, so an idle
                    # link loss is reported as well.
                    if is_timeout and retry == 1:
                        self._timeout.set()
                        if self._timeout_cnt.increase() == 3:
                            msg = 'The number of timeouts exceeds the upper limit'
                            self.error_msg(msg)
                            self.send_event(self._event_cls.connection_lost(msg))

                    self.error_msg(f'[{self.__class__.__name__}] Communication warning: {e}({request})')
                    # Record the last attempt even for a cancelled or periodic request,
                    # they do not report an event but still own a section
                    self._latest_section = CommunicationSection(request, e)

                    if retry < max_retry_times and self._request_can_continue(request, worker):
                        self.warn_msg(f'[{self.__class__.__name__}] retry[{retry}]: {e}({request})')
                        self._flush_request(request)
                        self._retry_wait(request, retry)
                        continue

                    # Retries only go to the log: report to the upper computer once,
                    # and do not report requests nobody is waiting for anymore
                    if request.is_cancelled() or is_periodic:
                        break

                    type_ = CommunicationEvent.Type.Timeout if is_timeout else CommunicationEvent.Type.Warning
                    if is_timeout:
                        self._timeout_notified.set()
                    self.send_event(self._event_cls(type_=type_, data=f'{e}'))
                    break
                except self._catch_exception as e:
                    self.error_msg(f'[{self.__class__.__name__}] Communication exception: {e}({request})')
                    self._latest_section = CommunicationSection(request, e)
                    # A worker of a previous connection must not tear down the new one
                    if self._worker_active(worker):
                        self.disconnect(send_event=True)
                        self.send_event(self._event_cls.exception(f'Communication exception：{e}'))
                    break

        if sent and not responded and self._worker_active(worker):
            # Nobody reads the response of this request anymore, drop what already
            # arrived and let the next request settle before it is sent
            self._dirty.set()
            try:
                self._transmit.flush_with_timeout(self.FlushTimeout)
            except Exception as e:
                self.error_msg(f'[{self.__class__.__name__}] Discard stale input failed: {e}')

        if not request.is_cancelled():
            request.fail()

    def thread_comm_with_device(self, worker: WorkerContext):
        while self._worker_active(worker):
            try:
                _, request = self._queue.get(timeout=0.01)
            except (queue.Empty, TypeError) as e:
                if not isinstance(e, queue.Empty):
                    self.send_event(CommunicationEvent.exception(f'{e}'))
                continue

            if not isinstance(request, CommunicationObject):
                continue

            self._active_request = request
            try:
                self._handle_request(request, worker)
            except Exception as e:
                # An unexpected transport error must not kill the worker silently:
                # report it, fail the request and drop the connection
                self.error_msg(f'[{self.__class__.__name__}] Unhandled request exception: {e}\n'
                               f'{traceback.format_exc()}')
                self._latest_section = CommunicationSection(request, e)
                if not request.is_cancelled():
                    request.fail()
                if self._worker_active(worker):
                    self.disconnect(send_event=True)
                    self.send_event(self._event_cls.exception(f'Communication exception：{e}'))
                break
            finally:
                if self._active_request is request:
                    self._active_request = None

        # Exit path: the stop event is surely set, only check it is still the owner
        if self._worker_id.data == worker.id:
            self._cancel_pending_requests()

        print(f'[{self.__class__.__name__}]: thread_comm_with_device exit(worker={worker.id},'
              f' stop={worker.stop_event.is_set()})!!!')
