# Simple 485 Remastered

_A modern, rewritten, and enhanced version of the original [Simple485](https://github.com/rzeman9/Simple485) and [pySimple485](https://github.com/rzeman9/pySimple485) libraries._

[![License: GPL-3.0](https://img.shields.io/badge/License-GNU%20GPLv3-green.svg)](https://www.gnu.org/licenses/gpl-3.0)
![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)

A modern, robust, and easy-to-use Python library for Master-Slave communication over an RS485 serial bus.

This library provides a high-level API to handle the complexities of RS485 communication, including packet framing, error checking, message retries, and transceiver direction control, allowing you to focus on your application's logic.

## Project Background

This project is a complete, from-scratch rewrite inspired by the foundational work of **[rzeman9](https://github.com/rzeman9)** on [Simple485](https://github.com/rzeman9/Simple485) (for C++) and [pySimple485](https://github.com/rzeman9/pySimple485).

The goal of this "remastered" version is to build upon the original concepts with a focus on:

- **Modern Python Features:** Utilizing modern language features and a fully type-hinted codebase.
- **Simplified Threading:** Providing a clear, easy-to-use threaded API for synchronous, blocking communication.
- **Testability:** A comprehensive suite of automated unit tests and hardware integration scripts.
- **Extensive Documentation:** Including detailed API documentation, usage examples, and test guides.

Full credit goes to the original author for the protocol design and initial implementation that inspired this library.

## Key Features

- **Clear Master/Slave Architecture:** A simple and powerful model where a Master node initiates requests and Slave nodes respond.
- **Simple Threaded Interface:** The `ThreadedMaster` class provides a user-friendly, synchronous (blocking) API. It runs all the complex I/O in a background thread, so you can just call a method and get a response.
- **Automatic Retries and Timeouts:** The master automatically handles unresponsive slaves by retrying requests a configurable number of times before timing out.
- **Robust Packet Protocol:** Uses a CRC-16 (CCITT-FALSE) over the addresses, the transaction ID, the length and the payload, and a well-defined packet structure that prevents framing errors. Every node on a bus needs a version with the same checksum: packets from a version with the older one-byte checksum are dropped.
- **GPIO Transceiver Control:** Built-in support for automatically controlling the `DE/RE` pins on common RS485 transceivers via Raspberry Pi GPIO.
- **Well-Documented and Tested:** A complete suite of documentation, unit tests, and real-world hardware test scripts.

## Installation

This project uses `uv` for fast, modern package management.

1. **Clone the repository:**

   ```bash
   git clone https://github.com/Me-Phew/simple485-remastered.git
   cd simple485-remastered
   ```

2. **Install `uv`:**
   If you don't have `uv` installed, you can get it via `pip`:

   ```bash
   pip install uv
   ```

3. **Create and activate a virtual environment:**

   ```bash
   uv venv
   source .venv/bin/activate
   ```

   _(On Windows, use `.venv\Scripts\activate`)_

4. **Sync dependencies:**
   This command reads the `uv.lock` file and installs the exact versions of all dependencies into your virtual environment.

   ```bash
   uv sync
   ```

> **Note on Raspberry Pi (or other GPIO-capable systems):** For use with GPIO control, ensure `lgpio` is included in your project's dependencies before the lock file is generated.

## Core Concepts

The library is built on a few key ideas:

- **Master/Slave Roles:** The **Master** is the only node that can initiate a conversation. It sends a `Request` to a specific **Slave**. The Slave listens for requests, processes them, and sends back a `Response`.
- **`ThreadedMaster` (Recommended Approach):** This is the easiest way to use the library. You instantiate it, start its `run_loop()` in a background thread, and then your main application thread can make simple, blocking calls to communicate with slaves.
- **`Master` & `Slave` (Advanced Approach):** For more complex applications (e.g., integration into an existing `asyncio` event loop), you can use the base `Master` and `Slave` classes and manage the I/O loop yourself.

## Testing

The project contains two distinct test suites, each with a different purpose.

### Automated Tests (`/tests`)

These are unit and integration tests designed for a hardware-free environment. They use `pytest` and extensive mocking to verify the library's internal logic. They are fast, fully automated, and ideal for CI/CD pipelines.

- **To Run:** From the project root, execute:

  ```bash
  uv sync --group dev
  uv run pytest
  ```

- **Details:** See [`tests/README.md`](./tests/README.md) for more information on the test design and philosophy.

### Manual Hardware Tests (`/test_scripts`)

These scripts are designed to test the library's performance and robustness on real hardware. They are essential for verifying behavior in a real-world environment with physical RS485 transceivers and wiring.

- **To Run:**
  1. Edit the serial port names (e.g., `"COM9"`) inside the chosen master and slave scripts.
  2. On the slave device, start the slave script.
  3. On the master device, start the master script.
- **Details:** See [`test_scripts/README.md`](./test_scripts/README.md) for a breakdown of the available hardware tests.

## API at a Glance

The library's public API is focused on a few key components:

- **`ThreadedMaster`**: The recommended, thread-safe, synchronous Master class for most applications.
- **`Slave`**: The abstract base class for creating all slave devices. You must subclass it and implement `_handle_unicast_message`.
- **`Master`**: The advanced, non-threaded base class for custom Master implementations (e.g., for `asyncio` integration).
- **`Response`**: A simple data object that summarizes the result of a request, including success status, payload, and timing.
- **`RequestException`**: The primary exception to catch for handling failed requests, such as timeouts or invalid responses.
- **`ThreadedMaster.send_broadcast()`**: Returns after the message has left the port. Raises `BroadcastNotSentException` when the line was not free in time.
- **`ThreadedMaster.send_priority_broadcast()`**: For an emergency stop. It gives up the active request, empties the output queue, rejects the commands that already wait (`RequestPreemptedException`) and sends the message three times, so the slaves must accept repeated copies.
- **`ThreadedMaster.send_priority_request()`**: Like `send_request()`, but ahead of the other requests, for example to stop one device. A request to a silent slave is given up with `PreemptedByPriorityRequestException`, a slave that is just answering may finish. Requests to the same slave and broadcasts that already wait get the same exception, requests to other slaves go out afterwards. A priority broadcast goes ahead of it.
- **`ThreadedMaster.is_bus_running()`**: `False` when the communications thread has ended or is stuck, or the port is closed. Sending then raises `BusUnavailableException` at once. The master does not reopen the port: restart the process, or create a new master.
- **A computer that stands still**: a request whose time ran out in the meantime ends as unanswered, not with `BusUnavailableException`. A communications thread that hangs is reported at the latest 1 s after the timeout of the request and its retries.

## Contributing

Contributions are welcome! If you find a bug or have a feature request, please open an issue. If you'd like to contribute code, please feel free to fork the repository and submit a pull request.

## License

This project is licensed under the GNU General Public License v3.0; see the [LICENSE](LICENSE) file for details.

## Acknowledgements

This project is inspired by the original work of [rzeman9](https://github.com/rzeman9)
