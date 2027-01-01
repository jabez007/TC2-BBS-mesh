#!/usr/bin/env python3

"""
TC²-BBS Server for Meshtastic by TheCommsChannel (TC²)
Date: 02/27/2026
Version: 2.0.1

Description:
A modular Multi-Mode BBS Server. Orchestrates radio drivers,
database operations, and third-party integrations (JS8Call).
"""

import _thread
import contextlib
import logging
import os
import queue
import signal
import tempfile
import threading
import time

from pubsub import pub

from config_init import get_driver, init_cli_parser, initialize_config, merge_config
from database_core import get_db_path, initialize_database, set_db_path_from_config
from js8call_integration import JS8CallClient
from message_processing import init_executor, on_receive, shutdown_executor

try:
    from pubsub.core.topicmgr import TopicNameError
except ImportError:

    class TopicNameError(Exception):
        pass


# Global logging configuration
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# JS8Call logging setup
js8call_logger = logging.getLogger("js8call")
js8call_logger.setLevel(logging.DEBUG)
js8call_logger.propagate = False
js8call_handler = logging.StreamHandler()
js8call_handler.setLevel(logging.DEBUG)
js8call_formatter = logging.Formatter(
    "%(asctime)s - JS8Call - %(levelname)s - %(message)s", "%Y-%m-%d %H:%M:%S"
)
js8call_handler.setFormatter(js8call_formatter)
js8call_logger.addHandler(js8call_handler)

logger = logging.getLogger(__name__)


class BBSApp:
    """
    Main application controller for the TC²-BBS. 
    Manages hardware lifecycle, monitoring, and integration threads.
    """

    def __init__(self, stop_timeout=None):
        """
        Initializes the application state and synchronization primitives.

        Args:
            stop_timeout (int, optional): Seconds after a stop signal until the
                process exits, finished or not. Without it, a stuck radio can
                keep the process running.
        """
        self.stop_timeout = stop_timeout
        self.config = None
        self.args = None
        self.driver = None
        self.js8call_client = None
        self.js8_thread = None
        self.js8_thread_lock = threading.Lock()

        self.last_rx_time = time.time()
        self.last_rx_lock = threading.Lock()

        self.heartbeat_path = None
        self.watchdog_timeout = 300
        self.keepalive_interval = 120
        self.heartbeat_interval = 10
        self.running = True

    def _display_banner(self):
        """
        Prints the application splash screen to stdout.
        """
        banner = """
████████╗ ██████╗██████╗       ██████╗ ██████╗ ███████╗
╚══██╔══╝██╔════╝╚════██╗      ██╔══██╗██╔══██╗██╔════╝
   ██║   ██║      █████╔╝█████╗██████╔╝██████╔╝███████╗
   ██║   ██║     ██╔═══╝ ╚════╝██╔══██╗██╔══██╗╚════██║
   ██║   ╚██████╗███████╗      ██████╔╝██████╔╝███████║
   ╚═╝    ╚═════╝╚══════╝      ╚═════╝ ╚═════╝ ╚══════╝
Multi-Mode BBS Engine
"""
        print(banner)

    def _setup_config(self):
        """
        Orchestrates configuration loading and system-wide initialization.
        """
        self.args = init_cli_parser()

        # Heartbeat Setup
        self.heartbeat_path = os.environ.get("BBS_HEARTBEAT_PATH")
        if self.heartbeat_path is None:
            runtime_dir = os.path.join(os.getcwd(), "run")
            try:
                os.makedirs(runtime_dir, exist_ok=True)
            except OSError as e:
                # Only the healthcheck needs the file, so the BBS can run without it.
                logger.warning(
                    f"Can't create the folder for the heartbeat file, so the healthcheck will fail: {e}. "
                    "Set BBS_HEARTBEAT_PATH to a file the BBS can write."
                )
            self.heartbeat_path = os.path.join(runtime_dir, "bbs_heartbeat")
        # Replaces a file left by a killed server. After a reboot the monotonic
        # clock restarts, so an old expiry could be hours in the future. This has
        # to come before anything that can stop the startup.
        self._write_heartbeat("STARTING")

        config_file = self.args.config if self.args.config else "config.ini"
        self.config = initialize_config(config_file)
        merge_config(self.config, self.args)

        # Database Setup
        set_db_path_from_config(self.config["config"])
        if not initialize_database():
            # Every command needs the database, so running without it only
            # fails each request. Exiting lets the supervisor surface the error.
            logger.error(f"Could not initialize the database at {get_db_path()}. Exiting.")
            raise SystemExit(1)

        # Monitor Settings
        self.watchdog_timeout = self._get_env_int("BBS_WATCHDOG_TIMEOUT", 300)
        
        parsed_keepalive = self._get_env_int("BBS_KEEPALIVE_INTERVAL", None)
        if parsed_keepalive is not None:
            self.keepalive_interval = parsed_keepalive
        else:
            self.keepalive_interval = self.config.get('keepalive_interval', 120)

        self.heartbeat_interval = self.config.get('heartbeat_interval', 10)
        if self.heartbeat_interval <= 0:
            logger.warning(f"Ignoring heartbeat_interval = {self.heartbeat_interval}; it must be positive. Using 10.")
            self.heartbeat_interval = 10

        # Low power mode overrides intervals to minimize radio traffic and local CPU cycles.
        if self.config.get('low_power'):
            self.heartbeat_interval = 120
            self.keepalive_interval = max(self.keepalive_interval, 300)
            logger.info(f"Low power mode enabled. Adjusting intervals: Heartbeat={self.heartbeat_interval}s, Keepalive={self.keepalive_interval}s")

        # On a quiet mesh, the reply to a keepalive is all that resets the
        # watchdog, so a keepalive has to go out and be answered before it fires.
        min_watchdog = 2 * self.keepalive_interval
        if self.watchdog_timeout < min_watchdog:
            logger.warning(f"Raising the watchdog timeout from {self.watchdog_timeout}s to {min_watchdog}s, twice the keepalive interval.")
            self.watchdog_timeout = min_watchdog

        # The monitoring loop sleeps for the heartbeat interval, so it has to
        # wake often enough to send that keepalive and see the reply in time.
        max_heartbeat = max(1, self.keepalive_interval // 2)
        if self.heartbeat_interval > max_heartbeat:
            logger.warning(f"Lowering the heartbeat interval from {self.heartbeat_interval}s to {max_heartbeat}s, half the keepalive interval.")
            self.heartbeat_interval = max_heartbeat

        logger.info(
            f"BBS Starting. Watchdog: {self.watchdog_timeout}s, Keepalive: {self.keepalive_interval}s, Heartbeat: {self.heartbeat_interval}s"
        )

    def _get_env_int(self, key, default):
        """
        Safely retrieves and parses an integer from the environment.

        Args:
            key (str): The environment variable name.
            default (int): Fallback value if parsing fails or result is non-positive.

        Returns:
            int: The parsed value or the default.
        """
        try:
            val = int(os.environ.get(key, default))
            return val if val > 0 else default
        except (ValueError, TypeError):
            return default

    def _write_heartbeat(self, status):
        """
        Atomically writes the status and when it expires, for docker/healthcheck.py.
        Uses a temp-and-move strategy to ensure external monitors never see partial writes.

        Args:
            status (str): 'CONNECTED' while a radio session is up. Anything
                else is unhealthy.
        """
        # A server that misses two updates counts as hung. The minute allows for
        # a slow cycle. The clock is monotonic because a Pi has no battery-backed
        # clock, so its wall clock jumps when it syncs after boot.
        expires_at = time.monotonic() + max(60, 2 * self.heartbeat_interval)
        content = f"{expires_at}|{status}"
        dir_name = os.path.dirname(self.heartbeat_path)
        base_name = os.path.basename(self.heartbeat_path)
        temp_path = None

        try:
            with tempfile.NamedTemporaryFile(
                "w", dir=dir_name, prefix=f".{base_name}", delete=False
            ) as tf:
                temp_path = tf.name
                tf.write(content)
            os.replace(temp_path, self.heartbeat_path)
        except OSError as e:
            logger.debug(f"Heartbeat write failed: {e}")
        finally:
            if temp_path:
                with contextlib.suppress(OSError):  # already moved, after a good write
                    os.remove(temp_path)

    def _handle_packet(self, packet, interface=None):
        """
        Subscriber callback for incoming mesh packets. Updates timers and routes data.

        Args:
            packet (dict): The incoming Meshtastic packet.
            interface: Raw radio interface supplied by Meshtastic. The BBS routes
                packets through its configured driver.
        """
        with self.last_rx_lock:
            self.last_rx_time = time.time()
        on_receive(packet, self.driver)

    def _wait(self, seconds):
        """
        Sleeps until the time is up or the BBS is asked to stop.

        A stop signal that arrives just before time.sleep() doesn't wake it, so
        this sleeps for a second at most before it checks running again.
        """
        deadline = time.monotonic() + seconds
        while self.running and (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(1, remaining))

    def _run_monitoring_cycle(self, raw_interface):
        """
        The main health monitoring loop for an active radio session.
        Implements a multi-layered watchdog (Hardware, Protocol, and Data levels).

        Args:
            raw_interface: The underlying library-level radio interface.
        """
        last_keepalive_sent = 0
        transport_watchdog_enabled = raw_interface is not None

        while self.running:
            now = time.time()

            if not transport_watchdog_enabled:
                self._write_heartbeat("CONNECTED")
                self._wait(self.heartbeat_interval)
                continue

            # Layer 1: Hardware-level check for TCP disconnects.
            if (
                self.config["interface_type"] == "tcp"
                and hasattr(raw_interface, "socket")
                and raw_interface.socket
            ):
                try:
                    raw_interface.socket.getpeername()
                except OSError:
                    logger.warning("TCP socket disconnected.")
                    break

            # Layer 2: Protocol-level check for interface responsiveness.
            is_conn = True
            if hasattr(raw_interface, "isConnected"):
                conn_status = raw_interface.isConnected
                is_conn = (
                    conn_status.is_set()
                    if isinstance(conn_status, threading.Event)
                    else (conn_status() if callable(conn_status) else bool(conn_status))
                )

            if not is_conn:
                logger.error("Radio interface disconnected.")
                break

            # Layer 3: Data-level check for prolonged mesh silence.
            with self.last_rx_lock:
                rx_delta = now - self.last_rx_time

            if rx_delta > self.watchdog_timeout:
                logger.warning(
                    f"Watchdog trigger: {int(rx_delta)}s of silence. Reconnecting..."
                )
                break

            # Send periodic probes to verify the radio is still accepting commands 
            # and to keep NAT/WiFi sessions active during quiet periods.
            if (
                rx_delta > self.keepalive_interval
                and (now - last_keepalive_sent) > self.keepalive_interval
            ):
                try:
                    logger.debug("Mesh quiet, sending keepalive...")
                    self.driver.send_keepalive()
                    last_keepalive_sent = now
                except Exception as e:
                    logger.warning(f"Keepalive failed: {e}")

            self._write_heartbeat("CONNECTED")
            self._wait(self.heartbeat_interval)

    def _session_cleanup(self):
        """
        Performs localized cleanup after a radio session terminates, 
        ensuring drivers and executors are safely released before a restart attempt.
        """
        try:
            pub.unsubAll(self.config["mqtt_topic"])
        except (TopicNameError, Exception) as e:
            logger.debug(f"Failed to unsubscribe from {self.config['mqtt_topic']}: {e}", exc_info=True)

        shutdown_executor(wait=False, cancel_futures=True)

        self._close_driver()
        self._write_heartbeat("DISCONNECTED")

    def _close_driver(self):
        if self.driver:
            try:
                # close() fences new packet work immediately, then drains any
                # driver calls already in progress before tearing down the radio.
                self.driver.close()
            except Exception:
                logger.exception("Error closing driver")
            self.driver = None

    def shutdown(self):
        """
        Final application-level shutdown, releasing all global resources.
        """
        logger.info("BBS Application shutting down...")
        self.running = False
        # A stop signal can interrupt _session_cleanup() before it closes the
        # radio. Close it first, because workers may be waiting on the radio.
        self._close_driver()
        shutdown_executor(wait=True)

        if self.js8call_client:
            with self.js8_thread_lock:
                self.js8call_client.close(lock=None)

        self._remove_heartbeat()

    def _remove_heartbeat(self):
        if self.heartbeat_path:
            with contextlib.suppress(OSError):
                os.remove(self.heartbeat_path)

    def _exit_if_stuck(self):
        """
        Ends the process if it is still running when the stop timeout is up.

        The radio library can wait on a stuck radio without a limit, in its
        close(), in a message worker, or in a timer that Python waits for before
        it exits. Nothing else ends those waits.
        """
        time.sleep(self.stop_timeout)
        self._remove_heartbeat()
        logged = queue.SimpleQueue()

        def log_reason():
            logger.error(f"Still stopping after {self.stop_timeout}s. Exiting without waiting for the radio.")
            logged.put(True)

        # Logging blocks when nothing reads the log output, so don't wait long.
        try:
            _thread.start_new_thread(log_reason, ())
            logged.get(timeout=0.5)
        finally:
            os._exit(1)

    def _handle_stop_signal(self, signum, frame):
        """
        Stops the BBS on SIGTERM (docker stop) or SIGINT (Ctrl-C).
        Clearing running first skips the reconnect delay, and raising
        KeyboardInterrupt unwinds the main thread into shutdown().
        Later stop signals are ignored so a second Ctrl-C can't cut
        shutdown() short. If it hangs, _exit_if_stuck() ends the process.

        This must not log or print. The signal can arrive while the main thread
        is writing a log line, and then a second write raises an error in here.
        For the same reason it can't use threading.Thread, which takes locks.
        """
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        self.running = False
        if self.stop_timeout:
            _thread.start_new_thread(self._exit_if_stuck, ())
        raise KeyboardInterrupt(signal.Signals(signum).name)

    def run(self):
        """
        The primary execution entry point. Implements the high-level retry loop 
        that keeps the BBS alive across transient hardware failures.
        """
        self._display_banner()

        # Before setup, which can take a while when it imports old databases.
        # In Docker this is process 1, which ignores SIGTERM without a handler.
        signal.signal(signal.SIGTERM, self._handle_stop_signal)
        signal.signal(signal.SIGINT, self._handle_stop_signal)

        try:
            self._setup_config()
            assert self.config is not None

            while self.running:
                try:
                    init_executor()

                    self.driver, raw_interface = get_driver(self.config)

                    pub.subscribe(self._handle_packet, self.config["mqtt_topic"])

                    # JS8Call integration runs in a dedicated thread to prevent blocking 
                    # the main Meshtastic reader loop during slow database queries.
                    if not self.js8call_client:
                        self.js8call_client = JS8CallClient(self.driver)
                        self.js8call_client.logger = js8call_logger
                    else:
                        self.js8call_client.driver = self.driver

                    with self.js8_thread_lock:
                        if (
                            self.js8call_client.db_conn
                            and not self.js8call_client.connected
                        ):
                            if not self.js8_thread or not self.js8_thread.is_alive():
                                logger.info("Starting JS8Call integration thread...")
                                self.js8_thread = threading.Thread(
                                    target=self.js8call_client.connect,
                                    args=(self.js8_thread_lock,),
                                    daemon=True,
                                )
                                self.js8_thread.start()

                    with self.last_rx_lock:
                        self.last_rx_time = time.time()

                    logger.info("BBS Session Active.")
                    self._run_monitoring_cycle(raw_interface)

                except Exception:
                    logger.exception("Session error. Cleanup and retrying...")
                finally:
                    self._session_cleanup()
                    self._wait(10)

        except KeyboardInterrupt as stop:
            logger.info(f"Received {stop}.")

        # Python can drop the KeyboardInterrupt, and then only the loop ends.
        self.shutdown()


if __name__ == "__main__":
    app = BBSApp(stop_timeout=8)  # Docker kills the BBS after 10 seconds
    app.run()
