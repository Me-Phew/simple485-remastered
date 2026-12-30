"""A low-level RS485 communication library."""

import logging
import threading
import time
from collections.abc import Collection

import serial

from .models import OutgoingMessage, ReceivedMessage, ReceivingMessage
from .protocol import (
    BITS_PER_BYTE,
    BROADCAST_ADDRESS,
    CRC_START,
    FIRST_NODE_ADDRESS,
    INTER_BYTE_TIMEOUT_MS,
    LAST_NODE_ADDRESS,
    LINE_READY_TIME_MS,
    LONG_MESSAGE_RESPONSE_DELAY_MS,
    LONG_MESSAGE_RESPONSE_DELAY_THRESHOLD,
    MAX_MESSAGE_LEN,
    ControlSequence,
    ReceiverState,
    is_valid_node_address,
    update_crc,
)
from .utils import get_milliseconds, logger_factory, microseconds_to_seconds

#: Default time (s) to wait for the RS485 transceiver to switch between modes.
DEFAULT_TRANSCEIVER_TOGGLE_TIME_S = microseconds_to_seconds(100)


class Simple485Remastered:
    """A low-level class representing a single node on an RS485 bus.

    This class handles the core logic for sending and receiving data packets
    according to a defined protocol. It manages the serial interface, an optional
    GPIO pin for transceiver direction control (TX/RX), and implements a state
    machine for parsing incoming byte streams.

    The user is expected to instantiate this class and then call the `loop()`
    method repeatedly and frequently to process
    incoming and outgoing data.

    Attributes:
        _logger (logging.Logger): A logger for this instance.
        _interface (serial.Serial): The pySerial object for communication.
        _address (int): The unique address of this node on the bus.
        _transceiver_toggle_time_s (Optional[float]): Time in seconds to wait for the
            RS485 transceiver to switch between transmit and receive modes.
        _received_messages (List[ReceivedMessage]): A queue for fully parsed
            incoming messages.
        _output_messages (List[OutgoingMessage]): Packets waiting for transmission.
    """

    def __init__(
        self,
        *,
        interface: serial.Serial,
        address: int,
        transceiver_toggle_time_s: float | None = DEFAULT_TRANSCEIVER_TOGGLE_TIME_S,
        transmit_mode_pin: int | None = None,
        use_rts_for_transmit_mode: bool = False,
        tx_active_high: bool = True,
        log_level: int = logging.INFO,
    ):
        """Initializes the Simple485 node.

        Args:
            interface (serial.Serial): A pre-configured pySerial interface object
            address (int): The unique address for this node, which must be
                between FIRST_NODE_ADDRESS and LAST_NODE_ADDRESS
            transceiver_toggle_time_s (Optional[float]): The time in seconds to wait for
                the RS485 transceiver to switch between transmit and receive modes.
            transmit_mode_pin (Optional[int]): The BCM GPIO pin number used to
                control the transmit enable on an RS485 transceiver.
            use_rts_for_transmit_mode (bool): If True, uses the RTS line for
                controlling the RS485 transceiver.
            tx_active_high (bool): If True, the transmit mode is active when
                the transmit mode pin or RTS line is high. Otherwise, it is active low.
            log_level (int): The logging level for this instance

        Raises:
            ValueError: If the provided address is not within the valid range.
            ValueError: If the transceiver toggle time is not a positive float.
            ValueError: If `transmit_mode_pin` and `use_rts_for_transmit_mode` are used at the same time.
            ImportError: If a `transmit_mode_pin` is specified but the
                `lgpio` library cannot be imported.
        """
        self._logger: logging.Logger = logger_factory.get_logger(self.__class__.__name__, level=log_level)

        self._interface = interface

        if not is_valid_node_address(address):
            raise ValueError(
                f"Invalid address: {address}. "
                f"Node's address must be an integer between {FIRST_NODE_ADDRESS} and {LAST_NODE_ADDRESS} inclusive."
            )

        self._address = address

        self._transceiver_toggle_time_s = transceiver_toggle_time_s
        if self._transceiver_toggle_time_s <= 0:
            raise ValueError(
                f"Invalid transceiver toggle time: {self._transceiver_toggle_time_s}. "
                "It must be a positive float representing seconds."
            )

        if transmit_mode_pin is not None and use_rts_for_transmit_mode:
            raise ValueError(
                "Cannot specify both 'transmit_mode_pin' and 'use_rts_for_transmit_mode'. "
                "Choose one method for transceiver control."
            )

        self._transmit_mode_pin = transmit_mode_pin
        self._use_rts_for_transmit_mode = use_rts_for_transmit_mode
        self._tx_active_high = tx_active_high

        self._gpio_chip_handle = None

        self._last_bus_activity = get_milliseconds()
        self._receiver_state: ReceiverState = ReceiverState.IDLE
        self._receiving_message: ReceivingMessage | None = None
        self._received_messages: list[ReceivedMessage] = []
        self._next_response_delay_ms: int = LINE_READY_TIME_MS
        self._output_messages: list[OutgoingMessage] = []

        self._is_open: bool = False
        self._failed_writes = 0
        self._writes_fail_since_ms: int | None = None
        # close() can be called from two threads at once; the GPIO handle may be freed only once.
        self._close_lock = threading.Lock()

        self._logger.debug(f"Initialized {self.__class__.__name__} with address {self._address}")

    def __enter__(self) -> "Simple485Remastered":
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.close()
        return False

    def is_open(self) -> bool:
        """Returns True if the bus is open, False otherwise."""
        return self._is_open

    def get_failed_writes(self) -> int:
        """Returns how many attempts to transmit have failed since the last successful one."""
        return self._failed_writes

    def get_write_failure_time_ms(self) -> int:
        """Returns how long (ms) every attempt to transmit has failed, or 0 after a successful one."""
        if self._writes_fail_since_ms is None:
            return 0
        return get_milliseconds() - self._writes_fail_since_ms

    def _count_failed_write(self) -> None:
        self._failed_writes += 1
        if self._writes_fail_since_ms is None:
            self._writes_fail_since_ms = get_milliseconds()

    def open(self):
        """Opens the bus."""
        if self._is_open:
            self._logger.warning("Bus is already open. Ignoring redundant open() call.")
            return

        self._logger.debug("Opening bus and initializing GPIO pins.")

        self._init_serial_interface()
        self._init_transceiver_control()

        self._is_open = True

    def get_last_bus_activity(self) -> int:
        """Returns the timestamp of the last recorded bus activity in milliseconds."""
        return self._last_bus_activity

    def get_address(self) -> int:
        """Returns the configured address of the node."""
        return self._address

    def set_address(self, address: int) -> None:
        """Sets a new address for the node.

        Args:
            address (int): The new address to assign to the node.

        Raises:
            ValueError: If the new address is invalid.
        """
        if not is_valid_node_address(address):
            raise ValueError(
                f"Invalid address: {address}. "
                f"Node's address must be an integer between {FIRST_NODE_ADDRESS} and {LAST_NODE_ADDRESS} inclusive."
            )

        self._logger.info(f"Changing address from {self._address} to {address}")
        self._address = address

    def _enable_transmit_mode(self) -> None:
        """Activates the transmit mode on the RS485 transceiver via GPIO."""
        needs_manual_toggle = self._transmit_mode_pin is not None or self._use_rts_for_transmit_mode
        if not needs_manual_toggle:
            return

        if self._use_rts_for_transmit_mode:
            self._interface.rts = self._tx_active_high
        else:
            self._lgpio.gpio_write(self._gpio_chip_handle, self._transmit_mode_pin, self._tx_active_high)

        # Allow time for the transceiver to switch state
        time.sleep(self._transceiver_toggle_time_s)

    def _disable_transmit_mode(self) -> None:
        """Deactivates transmit mode, returning the transceiver to receive mode."""
        needs_manual_toggle = self._transmit_mode_pin is not None or self._use_rts_for_transmit_mode
        if not needs_manual_toggle:
            return

        if self._use_rts_for_transmit_mode:
            self._interface.rts = not self._tx_active_high
        else:
            self._lgpio.gpio_write(self._gpio_chip_handle, self._transmit_mode_pin, not self._tx_active_high)

        # Allow time for the transceiver to switch state
        time.sleep(self._transceiver_toggle_time_s)

    def _init_serial_interface(self) -> None:
        """Initializes the serial interface for the bus."""
        if self._interface.is_open:
            self._logger.debug("Serial interface already open. Skipping initialization.")
            return

        try:
            self._interface.open()
        except Exception as e:
            self._logger.exception(f"Exception occurred while opening the serial interface: {e}")
            raise

    def _init_transceiver_control(self) -> None:
        """Initializes the configured transceiver control method (GPIO or RTS)."""
        if self._transmit_mode_pin is not None:
            self._logger.debug(f"Using GPIO pin {self._transmit_mode_pin} for transceiver control.")
            try:
                import lgpio

                self._lgpio = lgpio

                self._gpio_chip_handle = self._lgpio.gpiochip_open(0)
            except (ImportError, RuntimeError):
                self._logger.error(
                    "Enable pin configured but lgpio not available. "
                    "Ensure lgpio is installed and available to the Python interpreter."
                )
                raise

            self._lgpio.gpio_claim_output(self._gpio_chip_handle, self._transmit_mode_pin, not self._tx_active_high)

        elif self._use_rts_for_transmit_mode:
            self._logger.debug("Using RTS line for transceiver control.")

        self._disable_transmit_mode()

    def loop(self) -> None:
        """The main processing loop for the node, which must be called frequently.

        This method performs two main tasks:
        1.  Processes incoming bytes from the serial buffer using a state machine.
        2.  Transmits any pending outgoing messages if the bus is free.

        It also handles inter-byte timeouts, resetting the receiver state if
        bytes of a packet stop arriving within a configured time limit.
        """
        self._receive()
        self._transmit()

        if (
            self._receiver_state != ReceiverState.IDLE
            and self._receiving_message is not None
            and self._receiving_message.last_byte_timestamp is not None
            and get_milliseconds() > self._receiving_message.last_byte_timestamp + INTER_BYTE_TIMEOUT_MS
        ):
            self._logger.warning("Inter-byte timeout, resetting receiver state.")
            self._receiver_state = ReceiverState.IDLE
            self._receiving_message = None

    def pending_send(self) -> bool:
        """Checks if there are messages in the output queue waiting to be sent.

        Returns:
            bool: True if there are messages to send, False otherwise.
        """
        self._logger.debug(f"Pending send: {len(self._output_messages)}")
        return len(self._output_messages) > 0

    def send_message(self, dst_address: int, payload: bytes, transaction_id: int = 0) -> bool:
        """Constructs a packet and queues it for transmission.

        See `queue_message`, which returns the queued packet instead.

        Returns:
            bool: True if the message was successfully queued for sending.

        Raises:
            ValueError: If the payload is empty or exceeds MAX_MESSAGE_LEN.
        """
        self.queue_message(dst_address, payload, transaction_id)
        return True

    def queue_message(
        self, dst_address: int, payload: bytes, transaction_id: int = 0, *, idle_time_ms: int | None = None
    ) -> OutgoingMessage:
        """Constructs a packet and queues it for transmission.

        This method does not send the message immediately. It builds the full
        byte packet and adds it to an output queue. The `loop()` method is
        responsible for the actual transmission when the bus is ready.

        Args:
            dst_address (int): The address of the destination node
            payload (bytes): The data payload to send
            transaction_id (int, optional): An ID to correlate requests and
                responses. Defaults to 0, which means no response is expected.
            idle_time_ms (int, optional): How long the line must be idle before the
                packet may go out. By default this depends on the last received message.

        Returns:
            OutgoingMessage: The queued packet, whose `is_sent` tells when it has left the port.

        Raises:
            ValueError: If the payload is empty or exceeds MAX_MESSAGE_LEN.
        """
        message_len = len(payload)

        if message_len == 0:
            raise ValueError("Cannot send an empty message. Why would you even do that?")

        if message_len > MAX_MESSAGE_LEN:
            raise ValueError(f"Message length exceeds maximum length of {MAX_MESSAGE_LEN} bytes.")

        # Construct the packet header
        text_buffer = (
            ControlSequence.LF * 3
            + ControlSequence.SOH
            + bytes([dst_address])
            + bytes([self._address])
            + bytes([transaction_id])
            + bytes([message_len])
            + ControlSequence.STX
        )
        crc = update_crc(CRC_START, bytes([dst_address, self._address, transaction_id, message_len]) + payload)

        # Encode the payload using a 4-to-8 bit scheme with an inverted nibble checksum
        for i in range(message_len):
            # High nibble
            byte = payload[i] & 240
            byte = byte | (~(byte >> 4) & 15)
            text_buffer += bytes([byte])
            # Low nibble
            byte = payload[i] & 15
            byte = byte | ((~byte << 4) & 240)
            text_buffer += bytes([byte])

        # Append the packet footer
        text_buffer += ControlSequence.ETX + crc.to_bytes(2, "big") + ControlSequence.EOT + ControlSequence.LF * 2

        self._logger.debug(f"Queuing message, buffer: {text_buffer.hex()}, dest_address: {dst_address}")
        if idle_time_ms is None:
            idle_time_ms = max(LINE_READY_TIME_MS, self._next_response_delay_ms)
            self._next_response_delay_ms = LINE_READY_TIME_MS

        message = OutgoingMessage(
            buffer=text_buffer, dst_address=dst_address, transaction_id=transaction_id, idle_time_ms=idle_time_ms
        )
        self._output_messages.append(message)
        return message

    def discard_unsent(self, dst_address: int, transaction_id: int) -> bool:
        """Removes the packets of one request that are still waiting in the output queue.

        Returns:
            bool: True if there was such a packet, so the request has not reached the line.
        """
        kept_messages = [
            message
            for message in self._output_messages
            if (message.dst_address, message.transaction_id) != (dst_address, transaction_id)
        ]
        has_discarded = len(kept_messages) < len(self._output_messages)
        self._output_messages = kept_messages
        return has_discarded

    def discard_messages(self, messages: Collection[OutgoingMessage]) -> None:
        """Removes the given packets from the output queue."""
        self._output_messages = [message for message in self._output_messages if message not in messages]

    def discard_all_unsent(self) -> None:
        """Empties the output queue."""
        self._output_messages = []

    def available(self) -> int:
        """Returns the number of fully received messages waiting to be read.

        Returns:
            int: The number of messages in the input queue.
        """
        return len(self._received_messages)

    def read(self) -> ReceivedMessage:
        """Retrieves the oldest received message from the input queue.

        Returns:
            ReceivedMessage: The first available message.

        Raises:
            ValueError: If no messages are available to read.
        """
        if len(self._received_messages) == 0:
            raise ValueError("No messages available to read.")

        return self._received_messages.pop(0)

    def _process_byte(self, byte: bytes) -> None:
        """Processes a single byte according to the current receiver state."""

        match self._receiver_state:
            case ReceiverState.IDLE:
                # Waiting for the start of a new packet (SOH).
                if byte == ControlSequence.SOH:
                    self._receiver_state = ReceiverState.SOH_RECEIVED

                    t = get_milliseconds()
                    self._receiving_message = ReceivingMessage(timestamp=t, last_byte_timestamp=t)

            case ReceiverState.SOH_RECEIVED:
                # Received SOH, expecting destination address.
                self._receiving_message.dst_address = byte[0]
                self._receiver_state = ReceiverState.DEST_ADDRESS_RECEIVED

            case ReceiverState.DEST_ADDRESS_RECEIVED:
                # Expecting source address.
                self._receiving_message.src_address = byte[0]
                self._receiver_state = ReceiverState.SRC_ADDRESS_RECEIVED

            case ReceiverState.SRC_ADDRESS_RECEIVED:
                # Expecting transaction ID.
                self._receiving_message.transaction_id = byte[0]
                self._receiver_state = ReceiverState.TRANSACTION_ID_RECEIVED

            case ReceiverState.TRANSACTION_ID_RECEIVED:
                # Expecting message length.
                self._receiving_message.length = byte[0]
                if not (0 < self._receiving_message.length <= MAX_MESSAGE_LEN):
                    self._logger.warning(
                        f"Received invalid message length of: {self._receiving_message.length}. Dropping."
                    )
                    # Reset to IDLE because we don't know how to read the rest of the message.
                    self._receiver_state = ReceiverState.IDLE
                    self._receiving_message = None
                else:
                    self._receiver_state = ReceiverState.MESSAGE_LEN_RECEIVED

            case ReceiverState.MESSAGE_LEN_RECEIVED:
                # Expecting Start of Text (STX).
                if byte == ControlSequence.STX:
                    self._receiving_message.crc = update_crc(
                        CRC_START,
                        bytes(
                            [
                                self._receiving_message.dst_address,
                                self._receiving_message.src_address,
                                self._receiving_message.transaction_id,
                                self._receiving_message.length,
                            ]
                        ),
                    )
                    self._receiver_state = ReceiverState.STX_RECEIVED
                else:
                    self._logger.warning("Expected STX, but got other data. Dropping.")
                    # Reset to IDLE because the receive state is already corrupted.
                    self._receiver_state = ReceiverState.IDLE
                    self._receiving_message = None

            case ReceiverState.STX_RECEIVED:
                # Expecting payload data or End of Text (ETX).
                # This is a 4-to-8 bit encoding with an inverted nibble checksum.
                # Each payload byte is split into two 4-bit nibbles. Each nibble is
                # sent as a full byte where the upper 4 bits are the inverted
                # version of the lower 4 bits. This provides basic error checking.
                is_valid_encoded_byte = (~(((byte[0] << 4) & 240) | ((byte[0] >> 4) & 15))) & 0xFF == byte[0]

                if is_valid_encoded_byte:
                    if self._receiving_message.is_first_nibble:
                        # Store the high nibble and wait for the low nibble.
                        self._receiving_message.incoming = byte[0] & 240
                        self._receiving_message.is_first_nibble = False
                    else:
                        # Combine with low nibble to reconstruct the original byte.
                        self._receiving_message.is_first_nibble = True
                        self._receiving_message.incoming |= byte[0] & 15
                        decoded_byte = bytes([self._receiving_message.incoming])
                        self._receiving_message.payload_buffer += decoded_byte
                        self._receiving_message.crc = update_crc(self._receiving_message.crc, decoded_byte)
                    return  # Continue to next byte in payload

                # Check for the end of the payload.
                if byte == ControlSequence.ETX:
                    if len(self._receiving_message.payload_buffer) == self._receiving_message.length:
                        self._receiver_state = ReceiverState.ETX_RECEIVED
                    else:
                        self._logger.warning("ETX received but payload length is incorrect. Dropping.")
                        # Reset to IDLE because the message itself is corrupted.
                        self._receiver_state = ReceiverState.IDLE
                        self._receiving_message = None
                    return

                # If we get here, the byte is invalid.
                self._logger.warning("Invalid data byte. Dropping.")
                # Reset to IDLE because the message itself is corrupted.
                self._receiver_state = ReceiverState.IDLE
                self._receiving_message = None

            case ReceiverState.ETX_RECEIVED:
                # Expecting the high byte of the CRC. It is not compared yet: after a wrong one the receiver
                # would wait for a new packet, and take a low byte of 0x01 for its start.
                self._receiving_message.received_crc_high = byte[0]
                self._receiver_state = ReceiverState.CRC_HIGH_RECEIVED

            case ReceiverState.CRC_HIGH_RECEIVED:
                # Expecting the low byte of the CRC.
                if (self._receiving_message.received_crc_high << 8 | byte[0]) == self._receiving_message.crc:
                    self._receiver_state = ReceiverState.CRC_OK
                else:
                    # Reset to IDLE because the message itself is corrupted.
                    self._logger.warning("CRC mismatch. Dropping.")
                    self._receiver_state = ReceiverState.IDLE
                    self._receiving_message = None

            case ReceiverState.CRC_OK:
                # Expecting End of Transmission (EOT).
                if byte == ControlSequence.EOT:
                    is_for_us = (
                        self._receiving_message.dst_address == self._address
                        or self._receiving_message.dst_address == BROADCAST_ADDRESS
                    )

                    if is_for_us:
                        if self._receiving_message.length is not None and (
                            self._receiving_message.length > LONG_MESSAGE_RESPONSE_DELAY_THRESHOLD
                        ):
                            self._next_response_delay_ms = LONG_MESSAGE_RESPONSE_DELAY_MS
                        else:
                            self._next_response_delay_ms = LINE_READY_TIME_MS

                        # The Message is complete and valid. Create a ReceivedMessage object.
                        message = ReceivedMessage(
                            src_address=self._receiving_message.src_address,
                            dest_address=self._receiving_message.dst_address,
                            transaction_id=self._receiving_message.transaction_id,
                            length=self._receiving_message.length,
                            payload=self._receiving_message.payload_buffer,
                            _originating_bus=self,
                        )
                        self._received_messages.append(message)
                        self._logger.info(f"Successfully received message: {message}")
                    else:
                        self._logger.info("Received message for another address. Ignoring.")
                else:
                    self._logger.warning("Expected EOT. Dropping packet.")

                # Reset for the next message.
                self._receiver_state = ReceiverState.IDLE
                self._receiving_message = None

    def _receive(self) -> None:
        """Reads bytes from the serial interface and processes them."""
        while self._interface.in_waiting > 0:
            byte = self._interface.read(1)

            if byte is None or (byte == ControlSequence.NULL and self._receiver_state == ReceiverState.IDLE):
                # Some receivers may send NULL bytes when the bus is idle.
                # Because of that, we assume the bus is clear when we receive a NULL byte in the IDLE state.
                # We can ignore it and wait for the next byte.
                # * Note: Omitting this would set constantly reset self._last_bus_activity preventing transmission.
                continue

            self._last_bus_activity = get_milliseconds()
            self._logger.debug(f"Received byte: {byte.hex()} in state {self._receiver_state.name}")

            self._process_byte(byte)
            if self._receiving_message is not None:
                self._receiving_message.last_byte_timestamp = self._last_bus_activity

    def _transmit(self) -> bool:
        """Handles the transmission of the next message in the output queue.

        Checks if the bus is free (collision avoidance) before sending.
        Manages the transmit-enable pin state during the operation.

        Returns:
            bool: True if a message was sent, False otherwise.
        """
        if not self._output_messages:
            return False

        # Basic collision avoidance: wait for the line to be clear.
        message = self._output_messages[0]
        message_to_send = message.buffer
        if get_milliseconds() < self._last_bus_activity + message.idle_time_ms:
            self._logger.debug("Line not ready for transmission, waiting.")
            return False

        self._logger.debug(f"Attempting to transmit a message, buffer: {message_to_send.hex()}")

        try:
            self._enable_transmit_mode()
            self._interface.write(message_to_send)

            # Start with a standard safety margin for the sleep duration to account for OS/hardware latency.
            safety_margin_factor = 1.1

            # --- Two-Stage Wait for Transmission Completion ---
            # Stage 1: Ensure the OS buffer is empty by calling flush().
            # This makes the subsequent sleep timing much more reliable, as it starts
            # after the OS has handed all data to the hardware UART.
            try:
                self._interface.flush()
            except AttributeError:
                # If flush() isn't available (e.g., on certain pyserial backends),
                # we can't be sure when the OS has finished its part.
                # We increase the safety margin to compensate for this uncertainty.
                safety_margin_factor = 1.2

            # Stage 2: Calculate and wait for the time required for the physical
            # hardware (UART) to send all bits of the message over the wire.
            transmission_time_s = (
                (len(message_to_send) * BITS_PER_BYTE) / self._interface.baudrate
            ) * safety_margin_factor

            self._logger.debug(f"Message transmission time: {transmission_time_s:.2f} seconds")

            time.sleep(transmission_time_s)
        except serial.SerialException as e:
            self._count_failed_write()
            self._logger.error(f"Serial communication error: {e}. Message not sent. Will retry later.")
            return False
        except Exception as e:
            self._count_failed_write()
            self._logger.error(f"Unexpected error during transmission: {e}. Message not sent. Will retry later.")
            return False
        finally:
            # Crucially, always return to receive mode.
            self._disable_transmit_mode()

        # If we reach here, transmission was successful.
        self._failed_writes = 0
        self._writes_fail_since_ms = None
        self._last_bus_activity = get_milliseconds()
        self._output_messages.pop(0)
        message.is_sent = True
        self._logger.info("Message sent successfully, buffer: %s", message_to_send.hex())
        return True

    def close(self) -> None:
        """Closes the serial port and cleans up GPIO pins.

        This method should be called when the bus is no longer needed to ensure
        that all underlying hardware resources are released properly. It is safe
        to call from several threads: only the first call releases anything.
        """
        with self._close_lock:
            if not self._is_open:
                self._logger.warning("Bus is already closed. Ignoring redundant close() call.")
                return

            self._is_open = False
            self._logger.info("Closing bus and cleaning up GPIO pins.")

            if self._interface and self._interface.is_open:
                self._interface.close()
                self._logger.debug("Serial interface closed.")

            if self._gpio_chip_handle is not None:
                self._lgpio.gpio_free(self._gpio_chip_handle, self._transmit_mode_pin)
                self._lgpio.gpiochip_close(self._gpio_chip_handle)
                self._gpio_chip_handle = None
                self._logger.debug("GPIO cleaned up.")
