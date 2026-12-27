# Protocol Specification

The `my-harness` PLE competition harness communicates with the evaluator via a WebSocket-based
protocol. The harness implements the `taskbridge` library, which provides a `Session` object for
task interaction.

## Protocol Messages

- **Task**: The initial message from the evaluator contains the task `instruction`, the
  container's `workdir`, and environment limits (`agent_timeout_sec`).
- **Requests**: The agent makes requests to the evaluator (e.g., `exec`, `read_file`, `write_file`, `http`)
  with a unique `id`.
- **Results**: Evaluator responses include `ok`, `id` (matching the request), and the tool result
  (output, content_b64, size, etc.).
- **Log/Usage**: The agent sends `log` for progress/debugging and `usage` for model-token tracking.
- **Done**: The agent finalizes the task with a `done` message containing a `final_message`.

This harness implements the evaluator's defined protocol standard.
