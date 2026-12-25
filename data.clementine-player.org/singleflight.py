# -*- coding: utf-8 -*-
"""Shares one slow call between everyone who wants its result, like Go's
singleflight."""

import threading
from collections.abc import Callable
from concurrent.futures import Future


class SingleFlight[T]:
  """Makes a call for one thread at a time.

  Threads that ask while a call is being made wait for it, and get its result,
  or its exception, rather than make their own. Nothing is kept once it's done:
  the next thread to ask makes the call again.
  """

  def __init__(self) -> None:
    self._lock = threading.Lock()  # Never held during a call.
    self._flight: Future[T] | None = None

  def do(self, call: Callable[[], T]) -> T:
    """Returns call(), or what a call already being made returns.

    call mustn't use this same SingleFlight, as it would wait for itself.
    """
    with self._lock:
      flight = self._flight
      joining = flight is not None
      if flight is None:
        flight = self._flight = Future[T]()
    if joining:
      return flight.result()

    try:
      result = call()
    except BaseException as e:
      self._land()
      # SystemExit and the like are for this thread alone.
      flight.set_exception(
          e if isinstance(e, Exception) else RuntimeError('Call interrupted'))
      raise
    self._land()
    flight.set_result(result)
    return result

  def _land(self) -> None:
    with self._lock:
      self._flight = None
