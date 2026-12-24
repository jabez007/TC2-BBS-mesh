import logging
from concurrent.futures import ThreadPoolExecutor

from meshtastic import BROADCAST_NUM

logger = logging.getLogger(__name__)

# Use a thread pool to process messages without blocking the Meshtastic driver thread
executor = None


def init_executor():
    global executor
    if executor is None:
        logger.info("Initializing message processing executor...")
        executor = ThreadPoolExecutor(max_workers=5)
    return executor


def shutdown_executor(wait=True, cancel_futures=False):
    global executor
    if executor:
        logger.info(
            f"Shutting down message processing executor (wait={wait}, cancel_futures={cancel_futures})..."
        )
        try:
            # cancel_futures added in Python 3.9
            executor.shutdown(wait=wait, cancel_futures=cancel_futures)
        except TypeError:
            executor.shutdown(wait=wait)
        executor = None
        logger.info("Executor shut down.")


# Initialize at module load
init_executor()

from command_handlers import (
    handle_bb_steps,
    handle_bulletin_command,
    handle_channel_directory_command,
    handle_channel_directory_steps,
    handle_check_bulletin_command,
    handle_check_mail_command,
    handle_delete_mail_confirmation,
    handle_fortune_command,
    handle_help_command,
    handle_list_channels_command,
    handle_mail_command,
    handle_mail_steps,
    handle_post_bulletin_command,
    handle_post_channel_command,
    handle_quick_help_command,
    handle_read_bulletin_command,
    handle_read_channel_command,
    handle_read_mail_command,
    handle_send_mail_command,
    handle_stats_command,
    handle_stats_steps,
    handle_wall_of_shame_command,
)
from js8call_integration import (
    handle_group_message_selection,
    handle_js8call_command,
    handle_js8call_steps,
)
from mesh_integration import (
    add_bulletin,
    add_channel,
    add_mail,
    delete_bulletin,
    delete_mail,
    get_db_connection,
)
from utils import (
    get_node_id_from_num,
    get_node_short_name,
    get_user_state,
    send_message,
)

main_menu_handlers = {
    "q": handle_quick_help_command,
    "b": lambda sender_id, driver: handle_help_command(sender_id, driver, "bbs"),
    "u": lambda sender_id, driver: handle_help_command(sender_id, driver, "utilities"),
    "x": handle_help_command,
}

bbs_menu_handlers = {
    "m": handle_mail_command,
    "b": handle_bulletin_command,
    "c": handle_channel_directory_command,
    "j": handle_js8call_command,
    "x": handle_help_command,
}


utilities_menu_handlers = {
    "s": handle_stats_command,
    "f": handle_fortune_command,
    "w": handle_wall_of_shame_command,
    "x": handle_help_command,
}


bulletin_menu_handlers = {
    "g": lambda sender_id, driver: handle_bb_steps(
        sender_id, "0", 1, {"board": "General"}, driver, None
    ),
    "i": lambda sender_id, driver: handle_bb_steps(
        sender_id, "1", 1, {"board": "Info"}, driver, None
    ),
    "n": lambda sender_id, driver: handle_bb_steps(
        sender_id, "2", 1, {"board": "News"}, driver, None
    ),
    "u": lambda sender_id, driver: handle_bb_steps(
        sender_id, "3", 1, {"board": "Urgent"}, driver, None
    ),
    "x": handle_help_command,
}


board_action_handlers = {
    "r": lambda sender_id, driver, state: handle_bb_steps(
        sender_id, "r", 2, state, driver, None
    ),
    "p": lambda sender_id, driver, state: handle_bb_steps(
        sender_id, "p", 2, state, driver, None
    ),
    "x": handle_help_command,
}


def _sync_bulletin(message, driver):
    # Content may contain "|", so take the unique_id from the end first.
    head, unique_id = message.rsplit("|", 1)
    _, board, sender_short_name, subject, content = head.split("|", 4)
    add_bulletin(board, sender_short_name, subject, content, [], driver, unique_id=unique_id)


def _sync_mail(message, driver):
    head, unique_id = message.rsplit("|", 1)
    _, sender_id, sender_short_name, recipient_id, subject, content = head.split("|", 5)
    add_mail(sender_id, sender_short_name, recipient_id, subject, content, [], driver, unique_id=unique_id)


def _sync_bulletin_deletion(message, driver):
    unique_id = message.split("|")[1]
    delete_bulletin(unique_id, [], driver)


def _sync_mail_deletion(message, driver):
    unique_id = message.split("|")[1]
    logger.info(f"Processing delete mail with unique_id: {unique_id}")
    delete_mail(unique_id, get_recipient_id_by_mail(unique_id), [], driver)


def _sync_channel(message, driver):
    _, name, url, *_ = message.split("|")
    add_channel(name, url, bbs_nodes=[], driver=None)


# Messages from peer BBS nodes, by the text before the first "|". The handlers
# pass no peers on, so an update isn't echoed back.
sync_handlers = {
    "BULLETIN": _sync_bulletin,
    "MAIL": _sync_mail,
    "DELETE_BULLETIN": _sync_bulletin_deletion,
    "DELETE_MAIL": _sync_mail_deletion,
    "CHANNEL": _sync_channel,
}


def get_sync_handler(message):
    """Returns the handler for a peer's sync message, or None for ordinary text."""
    kind, separator, _ = message.partition("|")
    return sync_handlers.get(kind) if separator else None


def apply_sync_message(handler, message, driver):
    try:
        handler(message, driver)
    except (IndexError, ValueError):  # too few fields
        logger.warning(f"Malformed sync message: {message}")


# Commands that work from anywhere, matched by how the message starts.
quick_commands = [
    ("sm,,", lambda sender_id, message, driver: handle_send_mail_command(
        sender_id, message, driver, driver.bbs_nodes
    )),
    ("cm", lambda sender_id, message, driver: handle_check_mail_command(sender_id, driver)),
    ("pb,,", lambda sender_id, message, driver: handle_post_bulletin_command(
        sender_id, message, driver, driver.bbs_nodes
    )),
    ("cb,,", handle_check_bulletin_command),
    ("chp,,", handle_post_channel_command),
    ("chl", lambda sender_id, message, driver: handle_list_channels_command(sender_id, driver)),
]


def _handle_mailbox_steps(sender_id, message, step, state, driver):
    if step == 1:
        handle_read_mail_command(sender_id, message, state, driver)
    elif step == 2:
        handle_delete_mail_confirmation(sender_id, message, state, driver, driver.bbs_nodes)


# These take every reply themselves, including "x" and menu letters.
js8call_step_handlers = {
    "JS8CALL_MENU": lambda sender_id, message, step, state, driver: handle_js8call_steps(
        sender_id, message, step, driver, state
    ),
    "GROUP_MESSAGES": handle_group_message_selection,
}

# What a reply means while the sender is part-way through a command.
step_handlers = {
    "MAIL": lambda sender_id, message, step, state, driver: handle_mail_steps(
        sender_id, message, step, state, driver, driver.bbs_nodes
    ),
    "BULLETIN": lambda sender_id, message, step, state, driver: handle_bb_steps(
        sender_id, message, step, state, driver, driver.bbs_nodes
    ),
    "BULLETIN_READ": lambda sender_id, message, step, state, driver: handle_bb_steps(
        sender_id, message, 3, state, driver, driver.bbs_nodes
    ),
    "BULLETIN_POST": lambda sender_id, message, step, state, driver: handle_bb_steps(
        sender_id, message, 4, state, driver, driver.bbs_nodes
    ),
    "BULLETIN_POST_CONTENT": lambda sender_id, message, step, state, driver: handle_bb_steps(
        sender_id, message, 5, state, driver, driver.bbs_nodes
    ),
    "STATS": lambda sender_id, message, step, state, driver: handle_stats_steps(
        sender_id, message, step, driver
    ),
    "CHANNEL_DIRECTORY": handle_channel_directory_steps,
    "CHECK_MAIL": _handle_mailbox_steps,
    "CHECK_BULLETIN": lambda sender_id, message, step, state, driver: handle_read_bulletin_command(
        sender_id, message, state, driver
    ),
    "CHECK_CHANNEL": lambda sender_id, message, step, state, driver: handle_read_channel_command(
        sender_id, message, state, driver
    ),
    "LIST_CHANNELS": lambda sender_id, message, step, state, driver: handle_read_channel_command(
        sender_id, message, state, driver
    ),
}

# Where a menu letter is a choice. In any other command it is an answer to the
# current step (a subject, a short name, a content line).
menu_commands = {
    "MAIN_MENU", "MENU", "BULLETIN_MENU", "BULLETIN_ACTION", "STATS",
    "CHECK_MAIL", "CHECK_BULLETIN", "CHECK_CHANNEL", "LIST_CHANNELS", "CHANNEL_DIRECTORY",
}


def _get_menu_handler(letter, state):
    """Returns the handler for a menu letter, or None if it isn't a choice here."""
    command = state["command"] if state else "MAIN_MENU"
    if command not in menu_commands:
        return None
    if command == "BULLETIN_ACTION":
        handler = board_action_handlers.get(letter)
        return handler and (lambda sender_id, driver: handler(sender_id, driver, state))
    if command == "BULLETIN_MENU":
        return bulletin_menu_handlers.get(letter)
    if command == "MENU" and state["menu"] == "bbs":
        return bbs_menu_handlers.get(letter)
    if command == "MENU" and state["menu"] == "utilities":
        return utilities_menu_handlers.get(letter)
    return main_menu_handlers.get(letter)


def process_message(sender_id, message, driver):
    """Replies to a direct message, given where the sender is in the menus."""
    state = get_user_state(sender_id)
    text = message.lower().strip()
    # "<letter>x" counts as the letter on its own.
    if len(text) == 2 and text[1] == "x":
        text = text[0]

    for prefix, handler in quick_commands:
        if text.startswith(prefix):
            handler(sender_id, message.strip(), driver)
            return

    command = state["command"] if state else "MAIN_MENU"
    if command in js8call_step_handlers:
        js8call_step_handlers[command](sender_id, message, state["step"], state, driver)
        return

    menu_handler = _get_menu_handler(text, state)
    if text == "x":
        handle_help_command(sender_id, driver)
    elif menu_handler:
        menu_handler(sender_id, driver)
    elif command in step_handlers:
        step_handlers[command](sender_id, message, state["step"], state, driver)
    else:
        handle_help_command(sender_id, driver)


def on_receive(packet, driver):
    # Capture global executor locally to avoid TOCTOU races
    local_executor = executor
    if local_executor:
        try:
            future = local_executor.submit(_process_received_packet, packet, driver)
            future.add_done_callback(_log_future_exception)
        except RuntimeError:
            # Fallback if executor is shutting down
            logger.warning("Executor shutting down, processing packet synchronously")
            _process_received_packet_safe(packet, driver)
    else:
        logger.warning("Executor unavailable, processing packet synchronously")
        _process_received_packet_safe(packet, driver)


def _process_received_packet_safe(packet, driver):
    try:
        _process_received_packet(packet, driver)
    except Exception:
        logger.exception("Synchronous packet processing failed")


def _log_future_exception(future):
    try:
        future.result()
    except Exception:
        logger.exception("Background task failed with exception")


def _process_received_packet(packet, driver):
    try:
        if "decoded" in packet and packet["decoded"]["portnum"] == "TEXT_MESSAGE_APP":
            message_bytes = packet["decoded"]["payload"]
            message_string = message_bytes.decode("utf-8")
            sender_id = packet["from"]
            to_id = packet.get("to")
            sender_node_id = packet["fromId"]

            sender_short_name = get_node_short_name(sender_node_id, driver)
            receiver_short_name = (
                get_node_short_name(get_node_id_from_num(to_id, driver), driver)
                if to_id
                else "Group Chat"
            )

            logger.info(
                f"Received message from user '{sender_short_name}' ({sender_node_id}) to {receiver_short_name}"
            )
            logger.debug(
                f"Message content: {message_string[:50]}{'...' if len(message_string) > 50 else ''}"
            )  # Truncated content for debug only

            bbs_nodes = driver.bbs_nodes
            if sender_node_id in bbs_nodes:
                sync_handler = get_sync_handler(message_string)
                if sync_handler:
                    apply_sync_message(sync_handler, message_string, driver)
                else:
                    logger.info("Ignoring non-sync message from known BBS node")
            elif (
                to_id is not None
                and to_id != 0
                and to_id != 255
                and to_id == driver.get_my_node_num()
            ):
                process_message(sender_id, message_string, driver)
            else:
                logger.info("Ignoring message sent to group chat or from unknown node")
    except Exception:
        logger.exception("Error processing packet")


def get_recipient_id_by_mail(unique_id):
    # Fix for Mail Delete sync issue with proper resource management
    # Note: We do NOT wrap the connection in closing() here because get_db_connection()
    # returns a thread-local cached connection that must remain open for the thread lifecycle.
    try:
        conn = get_db_connection()
        with conn:
            c = conn.cursor()
            try:
                c.execute(
                    "SELECT recipient FROM mesh_mail WHERE unique_id = ?", (unique_id,)
                )
                result = c.fetchone()
                if result:
                    return result[0]
                return None
            finally:
                c.close()
    except Exception:
        logger.exception("Error in get_recipient_id_by_mail")
        return None
