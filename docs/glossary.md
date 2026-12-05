# Glossary

| Term | Meaning |
| --- | --- |
| **Session** | A directory with one transcript, its settings and meter, and command output. Resuming continues it. |
| **Transcript** | `transcript.json`: a JSON array of items the model sees. The model may edit it. |
| **Item** | One block of the transcript: `user`, `assistant`, `bash`, `meter`, or `harness`. |
| **Turn** | One model request, the commands it calls, and the meter line after them. |
| **Meter** | Turn number, context size, tokens, cost, and elapsed time, appended after each turn. |
| **Run** | Turns until the model replies without a tool call, or the provider fails. |
