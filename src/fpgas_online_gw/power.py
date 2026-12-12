"""Switching the power of a port: on, off, or a cycle (off and on again).

The rules are those of the site's own PoE views (snmp_switch.views in the poe package): a port is held after it was
switched, a cycle tries "on" three times, and nothing is reported as done that the switch did not confirm. That code
needs Django, so the order of the steps is here; every word to a switch is the poe package's (ports.open_power).

Each request runs in a thread of its own, so a caller that hangs up stops nothing. What must end switched on is noted on
disk before anything is sent (state.ToSwitchOn). While a port is noted and no request is at it, it is tried again in the
background (_switch_on): after a request whose "on" was not confirmed, and by the next service after a kill."""

import logging
import math
import subprocess
import threading
import time
from collections import defaultdict
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime

from snmp_switch import release
from snmp_switch.switches import PoeNotABoardPort, PoeRequestError

from fpgas_online_gw import ports, state
from fpgas_online_gw.errors import BusyError, ConfigError, HeldError, NotConfirmedError, RefusedError

log = logging.getLogger(__name__)

# Seconds until a port may be switched again, from when the switch confirmed the last action (Tim, 17 October 2026:
# about 10 from off to on, about 60 from on to off).
HOLDS = {"off": 10, "on": 60, "cycle": 60}

OFF_SECONDS = 0.5  # a cycle's pause between the confirmed "off" and "on"
ON_TRIES = 3  # a cycle's, ON_PAUSE seconds apart
ON_PAUSE = 1
QUEUE = 30  # the most seconds a request waits for another port of its switch
AGAIN_PAUSE = 10  # seconds between the tries to switch on a noted port in the background
BUSY_PAUSE = 1  # the same, when the switch was busy and nothing was sent
STORE_PAUSE = 10  # seconds between the tries to write a state file that is out of date
LOG_AGAIN = 600  # the least seconds between two log lines for such tries that fail, for each port


@dataclass(frozen=True)
class Done:
    state: str  # "on" or "off", as the switch said after the write
    at: str  # when it had said so
    next_in: int  # seconds until the port may be switched again


@dataclass(frozen=True)
class _Hold:
    seconds: int  # the action's HOLDS
    until: float  # time.monotonic(); infinite while the action runs


class Power:
    """One per process: the holds are in its memory."""

    def __init__(self, config, readings):
        """ConfigError when the last run left a port that may not be switched any more."""
        self._readings = readings
        self._never_switch = config.never_switch
        self._lease_release = config.lease_release
        self._to_switch_on = state.ToSwitchOn(config.state_dir)
        self._left = [self._left_port(switch, port, config) for switch, port in self._to_switch_on]
        self._lock = threading.Lock()  # for the next six
        self._held = {}  # {(switch, port): _Hold}
        self._threads = set()
        self._trying = set()  # the (switch, port) that have a _switch_on thread
        self._untaken = {}  # {(switch, port): BoardPort}, noted ones for which no such thread could be started
        self._storing = False  # whether a _store_again thread runs
        self._writing = defaultdict(threading.Lock)  # {switch: held by the one action that writes to it}
        self._stopping = threading.Event()

    def _left_port(self, switch, port, config):
        try:
            board = ports.board_port(str(switch), str(port), config.board_network)
            self._allowed(board)
        except (PoeRequestError, PoeNotABoardPort, RefusedError) as exc:
            why = "it is in 'never_switch'" if isinstance(exc, RefusedError) else "it is no access port any more"
            raise ConfigError(f"the last run may have left switch {switch} port {port} off, and this run may not "
                              f"switch it: {why}. See that it has its power, then take it out of "
                              f"{config.state_dir / state.NAME}") from None
        return board

    def _allowed(self, board):
        if (board.switch, board.port) in self._never_switch:
            raise RefusedError(f"switch {board.switch} port {board.port} is never switched: it is in 'never_switch' of "
                               "the gateway's configuration")

    def start(self, board, action):
        """Start "on", "off" or "cycle" on a ports.BoardPort. The Future of its Done; or of NotConfirmedError, or of
        BusyError when the switch had no time for it. Raised at once, with nothing sent: RefusedError, HeldError,
        BusyError, GatewayError."""
        self._allowed(board)
        key = (board.switch, board.port)
        opened = ports.open_power(board)
        # looking and taking is one step: of two requests that arrive together, one goes ahead
        with self._lock:
            if self._stopping.is_set():
                raise BusyError("the service is stopping; nothing was sent to the switch")
            held = self._held.get(key)
            if held and (left := held.until - time.monotonic()) > 0:
                if math.isinf(left):
                    what, wait = "is being switched now", held.seconds
                else:
                    what, wait = "was switched a moment ago", math.ceil(left)
                raise HeldError(f"switch {board.switch} port {board.port} {what}; try again in {wait} seconds. Nothing "
                                "was sent to the switch", wait)
            self._held[key] = _Hold(HOLDS[action], math.inf)
            future = Future()
            future.set_running_or_notify_cancel()  # nobody can cancel it
            try:
                self._thread(self._run, board, opened, self._writing[board.switch], action, future)
            except BaseException:
                del self._held[key]
                raise
        return future

    def _thread(self, target, *args):
        """Run `target` in a thread that finish() waits for. The caller has self._lock."""
        def run():
            try:
                target(*args)
            finally:
                with self._lock:
                    self._threads.discard(thread)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self._threads.add(thread)

    def _side_thread(self, board, what, target, *args):
        """_thread for what no answer may depend on: whether it could be started. If not, the log says so."""
        try:
            self._thread(target, *args)
        except RuntimeError as exc:
            log.error("switch %s port %s: no thread for %s: %s", board.switch, board.port, what, exc)
            return False
        return True

    def _run(self, board, opened, writing, action, future):
        key = (board.switch, board.port)
        result = fault = None
        try:
            if not writing.acquire(timeout=QUEUE):
                raise BusyError(f"switch {board.switch} is busy with its other ports; nothing was sent to it. Try "
                                "again in a few seconds")
            try:
                result = self._cycle(board, opened) if action == "cycle" else self._set(board, opened, action)
            finally:
                writing.release()
        except Exception as exc:
            fault = exc
        try:
            # before the answer, so that "try again at once" is true when it arrives
            with self._lock:
                if result:
                    self._held[key] = _Hold(result.next_in, time.monotonic() + result.next_in)
                else:
                    del self._held[key]
                    if key in self._to_switch_on:
                        self._untaken[key] = board
                for left in list(self._untaken.values()):
                    self._keep_trying(left, AGAIN_PAUSE)
        finally:
            if fault:
                future.set_exception(fault)
            else:
                future.set_result(result)

    def _write(self, board, opened, wanted):
        """One write: (when the switch had confirmed it, None), or (None, why it did not)."""
        at = fault = None
        try:
            says = opened.set(wanted == "on")
            at = datetime.now().astimezone().isoformat()
            if says != wanted:
                fault = f"the switch says {says or 'nothing of this port'}"
        except Exception as exc:
            fault = ports.without_community(f"{type(exc).__name__}: {exc}")
        # after a fault too: the switch may have done it
        self._readings.written(board.switch)
        return (None, fault) if fault else (at, None)

    def _ask(self, board, opened, wanted):
        """One write for a request: when the switch had confirmed it, or None, and then the log says why."""
        at, fault = self._write(board, opened, wanted)
        if fault:
            log.error("switch %s port %s: '%s' was not confirmed: %s", board.switch, board.port, wanted, fault)
        return at

    def _goes_on(self, board):
        """What an answer says of a port that is still noted."""
        if (board.switch, board.port) not in self._to_switch_on:
            return ""
        if self._stopping.is_set():
            return "" if self._to_switch_on.outdated else " The next start of the service switches it on."
        if self._to_switch_on.outdated:  # the next run may not know of it
            return " The service keeps trying to switch it on."
        return " The service keeps trying to switch it on, after a restart too."

    def _note(self, board, needed):
        """Note that the port must end on. GatewayError when the note is `needed` and cannot be stored."""
        self._to_switch_on.add((board.switch, board.port), needed)
        self._keep_storing(board)

    def _strike_off(self, board):
        self._to_switch_on.remove((board.switch, board.port))
        self._keep_storing(board)

    def _keep_storing(self, board):
        """If the state file is out of date, write it in the background until that succeeds."""
        with self._lock:
            if self._to_switch_on.outdated and not self._storing and not self._stopping.is_set():
                self._storing = self._side_thread(board, "the state file", self._store_again)

    def _store_again(self):
        while not self._stopping.wait(STORE_PAUSE):
            self._to_switch_on.store_again()
            with self._lock:
                if not self._to_switch_on.outdated:
                    self._storing = False
                    return

    def _set(self, board, opened, action):
        if action == "on":
            # sent even if it cannot be noted: refusing it would leave the port off
            self._note(board, needed=False)
        at = self._ask(board, opened, action)
        if at is None:
            raise NotConfirmedError(f"switch {board.switch} port {board.port}: the switch did not confirm '{action}', "
                                    f"so its power is not known.{self._goes_on(board)} It can be tried again at once")
        self._strike_off(board)
        if action == "off":
            self._release_leases(board, "power-off")
        return Done(action, at, HOLDS[action])

    def _cycle(self, board, opened):
        self._note(board, needed=True)
        off_at = self._ask(board, opened, "off")
        if off_at:
            time.sleep(OFF_SECONDS)
        # After a failed "off" too: the port may be off all the same. And not left at one try: a port must not stay off
        # because one answer of the switch was lost.
        for number in range(ON_TRIES):
            if number:
                time.sleep(ON_PAUSE)
            if on_at := self._ask(board, opened, "on"):
                self._strike_off(board)
                break
        if off_at:
            # the board has lost its power, whether or not "on" was confirmed
            self._release_leases(board, "power-cycle")
        if not on_at:
            raise NotConfirmedError(f"switch {board.switch} port {board.port} may be off: the switch did not confirm "
                                    f"'on', tried {ON_TRIES} times.{self._goes_on(board)} It can be tried again at "
                                    "once")
        if not off_at:
            raise NotConfirmedError(f"switch {board.switch} port {board.port}: the switch did not confirm 'off', so it "
                                    "is not known whether it was power cycled. It is on. It can be tried again at once")
        return Done("on", on_at, HOLDS["cycle"])

    def _release_leases(self, board, cause):
        if self._lease_release:
            with self._lock:
                self._side_thread(board, "the lease release", _release_leases, board, cause)

    def recover(self):
        """Go on, in the background, with what the last run had to leave."""
        for board in self._left:
            log.warning("switch %s port %s: the last run ended before the switch had confirmed it on; switching it on",
                        board.switch, board.port)
            with self._lock:
                self._keep_trying(board, 0)

    def _keep_trying(self, board, pause):
        """Switch a noted port on in the background, first after `pause` seconds, unless that is under way. The caller
        has self._lock. If no thread can be started, the end of the next request does it, or the next service."""
        key = (board.switch, board.port)
        self._untaken[key] = board
        if key in self._trying or self._stopping.is_set() or self._side_thread(
                board, "the tries to switch it on", self._switch_on, board, pause):
            self._trying.add(key)
            del self._untaken[key]

    def _switch_on(self, board, pause):
        """Try until the switch confirms "on", a request has settled the port, or the service stops."""
        key, logged = (board.switch, board.port), None
        while not self._stopping.wait(pause):
            with self._lock:
                # one step with the look: a request that notes the port again finds this thread, or starts a new one
                if key not in self._to_switch_on:
                    self._trying.discard(key)
                    return
            try:
                tried, fault = self._try_on(board)
            except Exception as exc:  # a switches file that is broken now may be whole at the next try
                tried, fault = True, ports.without_community(f"{type(exc).__name__}: {exc}")
            pause = AGAIN_PAUSE if tried else BUSY_PAUSE
            if tried and not fault:
                pause = 0  # nothing is left to do: the next look ends this thread
                log.warning("switch %s port %s: it is on again", *key)
            elif fault and (logged is None or time.monotonic() - logged >= LOG_AGAIN):
                logged = time.monotonic()
                log.error("switch %s port %s: it may be off: 'on' was not confirmed: %s. Trying every %s seconds", *key,
                          fault, AGAIN_PAUSE)

    def _try_on(self, board):
        """(whether "on" was sent, why it was not confirmed). Requests go before: nothing is sent while one for this
        switch runs or waits. The port is not held meanwhile, so a request that comes now is taken, and is sent next."""
        key = (board.switch, board.port)
        opened = ports.open_power(board)
        with self._lock:
            writing = self._writing[board.switch]
            if any(switch == board.switch and math.isinf(hold.until) for (switch, _), hold in self._held.items()):
                return False, None
            if key not in self._to_switch_on or not writing.acquire(blocking=False):
                return False, None
        try:
            at, fault = self._write(board, opened, "on")
            if at:
                self._strike_off(board)
                with self._lock:
                    # not over the hold of a request that has come meanwhile
                    self._held.setdefault(key, _Hold(HOLDS["on"], time.monotonic() + HOLDS["on"]))
        finally:
            writing.release()
        return True, fault

    def finish(self):
        """Take no more requests, and return when those under way have ended."""
        with self._lock:
            self._stopping.set()
        while True:
            with self._lock:
                threads = list(self._threads)
            if not threads:
                break
            for thread in threads:
                thread.join()
        self._to_switch_on.store_again()
        if self._to_switch_on.outdated:
            log.error("the state file is out of date at the end: the next start may switch on a port that was switched "
                      "off, or leave one off")


def _release_leases(board, cause):
    """Release the DHCP leases of a port whose power went, as snmp_switch.release.start_release does; that function asks
    Django's settings whether it may. The script's own log line says what it did."""
    where = f"switch {board.switch} port {board.port}"
    try:
        child = subprocess.Popen(release.argv(board.switch, board.port, cause), start_new_session=True)
    except OSError as exc:
        log.error("%s: the lease release did not start: %s", where, exc)
        return
    try:
        if status := child.wait(release.TIMEOUT):
            log.error("%s: the lease release ended with status %s", where, status)
    except subprocess.TimeoutExpired:  # it runs as root, so it cannot be ended from here
        log.error("%s: the lease release still runs after %s seconds", where, release.TIMEOUT)
