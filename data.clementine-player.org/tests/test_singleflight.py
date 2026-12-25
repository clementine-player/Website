# -*- coding: utf-8 -*-
"""Run from data.clementine-player.org with:
  uv run --no-project --python 3.12 python -m unittest tests/test_*.py
"""

import threading
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from unittest import mock

from singleflight import SingleFlight

# Only reached if something is broken: nothing here waits for time to pass.
TIMEOUT = 10
FOLLOWERS = 5


class Flight:
  """Has one thread make a call, and others join it before it's done."""

  def __init__(self, single, outcome):
    self._single = single
    self._outcome = outcome
    self._started = threading.Event()
    self._finish = threading.Event()
    self.calls = 0

  def _call(self):
    self.calls += 1
    self._started.set()
    if not self._finish.wait(TIMEOUT):
      raise TimeoutError
    if isinstance(self._outcome, BaseException):
      raise self._outcome
    return self._outcome

  def run(self):
    """Returns the leader's future, then the followers'."""
    joined = threading.Semaphore(0)

    class WatchedFuture(Future):
      # A follower has joined once it asks for the result.
      def result(self, timeout=None):
        joined.release()
        return super().result(timeout)

    with (mock.patch('singleflight.Future', WatchedFuture),
          ThreadPoolExecutor(1 + FOLLOWERS) as pool):
      try:
        leader = pool.submit(self._single.do, self._call)
        assert self._started.wait(TIMEOUT)
        followers = [pool.submit(self._single.do, self._call)
                     for _ in range(FOLLOWERS)]
        for _ in followers:
          assert joined.acquire(timeout=TIMEOUT)
      finally:
        self._finish.set()
    return leader, followers


class SingleFlightTest(unittest.TestCase):

  def setUp(self):
    self.single = SingleFlight()

  def test_returns_what_the_call_does(self):
    self.assertEqual(self.single.do(lambda: 42), 42)

  def test_none_is_a_result(self):
    self.assertIsNone(self.single.do(lambda: None))

  def test_calls_again_once_done(self):
    call = mock.Mock(side_effect=[1, 2])
    self.assertEqual(self.single.do(call), 1)
    self.assertEqual(self.single.do(call), 2)

  def test_calls_at_the_same_time_share_one(self):
    result = object()
    flight = Flight(self.single, result)
    leader, followers = flight.run()
    self.assertEqual(flight.calls, 1)
    for future in [leader, *followers]:
      self.assertIs(future.result(), result)

  def test_failure_is_shared_but_not_kept(self):
    error = ValueError('down')
    flight = Flight(self.single, error)
    leader, followers = flight.run()
    self.assertEqual(flight.calls, 1)
    for future in [leader, *followers]:
      self.assertIs(future.exception(), error)
    self.assertEqual(self.single.do(lambda: 'up'), 'up')

  def test_only_the_caller_is_told_to_exit(self):
    leader, followers = Flight(self.single, SystemExit(1)).run()
    self.assertIsInstance(leader.exception(), SystemExit)
    for future in followers:
      self.assertIsInstance(future.exception(), RuntimeError)
    self.assertEqual(self.single.do(lambda: 'next'), 'next')

  def test_separate_flights_do_not_wait_for_each_other(self):
    other = SingleFlight()
    self.assertEqual(self.single.do(lambda: other.do(lambda: 'other')), 'other')


if __name__ == '__main__':
  unittest.main()
