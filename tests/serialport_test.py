# -*- coding: utf-8 -*-
import logging
import unittest
from unittest import mock

from ..protocol.serialport import LoggingSerialPort


class SingleArgumentSerialPort:
    def __init__(self):
        self.calls = []

    def read(self, size=1):
        self.calls.append(size)
        return b'\x01'


class TimeoutSerialPort:
    def __init__(self):
        self.calls = []

    def read(self, size=1, timeout=None):
        self.calls.append((size, timeout))
        return b'\x02'


class FailingSerialPort:
    def __init__(self):
        self.calls = []

    def read(self, size=1, timeout=None):
        self.calls.append((size, timeout))
        raise TypeError('internal read failure')


class LoggingSerialPortTest(unittest.TestCase):
    def setUp(self):
        self.log_callback = mock.Mock()

    def test_read_without_timeout_support(self):
        serial_port = SingleArgumentSerialPort()
        logging_port = LoggingSerialPort(serial_port, self.log_callback)

        self.assertEqual(logging_port.read(4, timeout=0.2), b'\x01')
        self.assertEqual(serial_port.calls, [4])

    def test_read_with_timeout_support(self):
        serial_port = TimeoutSerialPort()
        logging_port = LoggingSerialPort(serial_port, self.log_callback)

        self.assertEqual(logging_port.read(4, timeout=0.2), b'\x02')
        self.assertEqual(serial_port.calls, [(4, 0.2)])

    def test_read_type_error_is_not_retried(self):
        serial_port = FailingSerialPort()
        logging_port = LoggingSerialPort(serial_port, self.log_callback)

        with self.assertRaisesRegex(TypeError, 'internal read failure'):
            logging_port.read(4, timeout=0.2)

        self.assertEqual(serial_port.calls, [(4, 0.2)])
        self.log_callback.assert_called_once_with(
            'RX failed: internal read failure', logging.ERROR
        )


if __name__ == '__main__':
    unittest.main()
