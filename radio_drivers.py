import _thread
import abc
import logging
import queue
import threading
from contextlib import contextmanager

from meshtastic.protobuf import admin_pb2, portnums_pb2

logger = logging.getLogger(__name__)


class DriverClosedError(RuntimeError):
    """Raised when a caller tries to use a driver that is closing or closed."""


class BaseRadioDriver(abc.ABC):
    """
    Abstract base class defining the required interface for all radio hardware
    drivers (e.g., Meshtastic, Mesh Core).
    """

    @property
    @abc.abstractmethod
    def bbs_nodes(self):
        """Returns known peer BBS nodes for sync and keepalive logic."""
        raise NotImplementedError

    @property
    @abc.abstractmethod
    def allowed_nodes(self):
        """Returns nodes that are authorized for administrative actions."""
        raise NotImplementedError

    @abc.abstractmethod
    def send_text(self, text, destination_id, want_ack=True):
        """
        Sends a text message to a specific destination.

        Args:
            text (str): The message content.
            destination_id (str): The destination node's ID.
            want_ack (bool): Whether to request a delivery acknowledgment.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def get_nodes(self):
        """
        Retrieves the list of all known nodes in the mesh.

        Returns:
            dict: Node data keyed by node_id.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def get_node_by_num(self, node_num):
        """
        Finds a node's data based on its numeric identifier.

        Args:
            node_num (int): The numeric ID of the node.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def get_my_node_id(self):
        """
        Retrieves the unique string ID of the local node.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def get_my_node_num(self):
        """
        Retrieves the numeric ID of the local node.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def get_short_name(self, node_id):
        """
        Retrieves the short name (alias) of a given node.

        Args:
            node_id (str): The unique string ID of the node.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def close(self):
        """
        Gracefully shuts down the radio hardware interface.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def send_keepalive(self):
        """
        Asks the local radio for a reply, without waiting for it.

        The reply arrives as an ordinary received packet, which shows the radio
        is still answering. Must not transmit over the air or block. Raises if
        the previous keepalive is still waiting to be sent.
        """
        raise NotImplementedError


class MeshtasticDriver(BaseRadioDriver):
    """
    Adapter for the Meshtastic Python library, mapping the standard BBS driver
    interface to Meshtastic-specific method calls.
    """

    # Seconds a repeated close() waits for the first one. Docker kills the BBS
    # 10 seconds after asking it to stop.
    REPEAT_CLOSE_TIMEOUT = 5

    def __init__(self, interface, bbs_nodes=None, allowed_nodes=None):
        """
        Initializes the driver with an active Meshtastic interface.

        Args:
            interface: An initialized meshtastic.stream_interface.StreamInterface.
            bbs_nodes (list, optional): Known peer BBS nodes for sync logic.
            allowed_nodes (list, optional): Nodes with administrative permissions.
        """
        self.interface = interface
        self._bbs_nodes = bbs_nodes if bbs_nodes is not None else []
        self._allowed_nodes = allowed_nodes if allowed_nodes is not None else []
        self._lifecycle = threading.Condition()
        self._active_calls = 0
        self._closing = False  # set for good by the first close(): no new calls
        self._closed = False
        self._keepalive_thread = None

    @contextmanager
    def _driver_call(self):
        """
        Serializes driver shutdown against in-flight operations.

        New callers are fenced out as soon as close() begins, while the closer
        waits for already-running driver calls to drain before the underlying
        Meshtastic interface is torn down.
        """
        with self._lifecycle:
            if self._closing:
                raise DriverClosedError("Radio driver is closing or already closed")
            self._active_calls += 1

        try:
            yield self.interface
        finally:
            with self._lifecycle:
                self._active_calls -= 1
                if self._active_calls == 0:
                    self._lifecycle.notify_all()

    @property
    def bbs_nodes(self):
        """Immutable list of peer BBS nodes for this session."""
        return self._bbs_nodes

    @property
    def allowed_nodes(self):
        """Immutable list of authorized administrator nodes for this session."""
        return self._allowed_nodes

    @property
    def myInfo(self):
        # Maintained for backward compatibility with the legacy server watchdog logic.
        with self._driver_call() as interface:
            return interface.myInfo

    @property
    def nodes(self):
        # Maintained for legacy code that performs direct dictionary access on node lists.
        with self._driver_call() as interface:
            return interface.nodes

    def send_text(self, text, destination_id, want_ack=True):
        with self._driver_call() as interface:
            return interface.sendText(
                text=text,
                destinationId=destination_id,
                wantAck=want_ack,
                wantResponse=False,
            )

    def get_nodes(self):
        with self._driver_call() as interface:
            return interface.nodes

    def get_node_by_num(self, node_num):
        for _, node in self.get_nodes().items():
            if node["num"] == node_num:
                return node
        return None

    def get_my_node_id(self):
        with self._driver_call() as interface:
            return interface.myInfo.my_node_id

    def get_my_node_num(self):
        with self._driver_call() as interface:
            return interface.myInfo.my_node_num

    def get_short_name(self, node_id):
        node_info = self.get_nodes().get(node_id)
        if node_info and node_info.get("user"):
            return node_info["user"].get("shortName")
        return None

    def send_keepalive(self):
        # Any send can wait on the radio without a limit, so the caller's thread
        # must not do it: the server's watchdog runs there. close() releases a
        # keepalive that is still waiting.
        if self._keepalive_thread and self._keepalive_thread.is_alive():
            raise RuntimeError("the radio hasn't accepted the previous keepalive")
        self._keepalive_thread = threading.Thread(
            target=self._request_own_metadata, name="radio-keepalive", daemon=True
        )
        self._keepalive_thread.start()

    def _request_own_metadata(self):
        # Not interface.getNode(): it waits up to 15 minutes for an answer and
        # then calls sys.exit(), which stops the whole BBS.
        try:
            with self._driver_call() as interface:
                interface.sendData(
                    admin_pb2.AdminMessage(get_device_metadata_request=True),
                    destinationId=interface.myInfo.my_node_num,
                    portNum=portnums_pb2.PortNum.ADMIN_APP,
                    wantResponse=True,
                )
        except DriverClosedError:
            logger.debug("Radio closed before the keepalive was sent")
        except Exception as e:
            logger.warning(f"Keepalive failed: {e}")

    def _transmit_queue_full(self):
        """
        Whether sending would wait for the radio.

        The library waits without a limit for space in the radio's transmit
        queue, and a radio that stopped never frees any.
        """
        status = self.interface.queueStatus
        return status is not None and status.free <= 0

    def _drop_unsent_messages(self):
        """Releases anything waiting for the radio's queue, including the library's own close()."""
        if self._transmit_queue_full():
            logger.warning("The radio's transmit queue is full. Dropping unsent messages to close.")
            self.interface.queue.clear()
            self.interface.queueStatus = None  # the library then assumes there is space

    def close(self):
        """
        Closes the radio once, after the driver calls in progress finish.

        A stop signal can interrupt this at any point, and then shutdown() calls
        it again. Python raises the signal's exception only in the main thread,
        so the work runs in its own thread, where nothing can cut it short.

        threading.Thread and Condition aren't safe here. An interruption inside
        them can leave their locks held. These calls have no such gap.
        """
        finished = queue.SimpleQueue()
        _thread.start_new_thread(self._close_once, (finished,))
        finished.get()

    def _close_once(self, finished):
        try:
            if self._claim_close():
                self._close_interface()
        finally:
            finished.put(None)

    def _close_interface(self):
        try:
            self._drop_unsent_messages()
            self.interface.close()
        except Exception:
            logger.exception("Error closing the radio")
        finally:
            with self._lifecycle:
                self._closed = True
                self._lifecycle.notify_all()

    def _claim_close(self):
        """
        Returns True to the one close that has to close the interface, once no
        driver call is using it. Any other close waits for that one.
        """
        with self._lifecycle:
            if self._closing:
                # The library can hang while it closes, and the BBS still has to stop.
                if not self._lifecycle.wait_for(lambda: self._closed, self.REPEAT_CLOSE_TIMEOUT):
                    logger.warning("The radio is still closing. Continuing without it.")
                return False

            self._closing = True
            while self._active_calls > 0:
                self._drop_unsent_messages()
                self._lifecycle.wait(timeout=0.5)
            return True


class MeshCoreStubDriver(BaseRadioDriver):
    """
    Placeholder driver for future Mesh Core integration.

    Provides a safe no-op environment for development without active radio
    hardware while preserving the configured peer topology and permission fence
    used by higher layers.
    """

    def __init__(self, config):
        """
        Args:
            config: The system configuration dictionary.
        """
        self.config = config
        self._bbs_nodes = list(config.get("bbs_nodes") or [])
        self._allowed_nodes = list(config.get("allowed_nodes") or [])
        logger.info("Mesh Core Driver Stub initialized (Hardware not yet connected)")

    @property
    def bbs_nodes(self):
        return self._bbs_nodes

    @property
    def allowed_nodes(self):
        return self._allowed_nodes

    def send_text(self, text, destination_id, want_ack=True):
        logger.info(f"MESH CORE STUB: Sending '{text}' to {destination_id}")
        return True

    def get_nodes(self):
        return {}

    def get_node_by_num(self, node_num):
        return None

    def get_my_node_id(self):
        return "MC-STUB"

    def get_my_node_num(self):
        return 0

    def get_short_name(self, node_id):
        return "Stub"

    def close(self):
        pass

    def send_keepalive(self):
        pass
