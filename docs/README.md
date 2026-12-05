# Rio documentation

Rio is a dead simple coding agent. It gives the model one `bash` tool and a
context file the model edits, and runs until the model replies without a tool call.

## Tutorials

- [Run your first task](tutorials/first-task.md)

## Guides

- [Configure providers and models](guides/providers.md)
- [Use Rio as a library](guides/library-usage.md)
- [Use a local llama-server model](guides/local-llama-server.md)
- [Continue a session](guides/sessions.md)

## Reference

- [Command-line interface](reference/cli.md)
- [Glossary](glossary.md)

## Explanation

- [How Rio runs tasks](explanation/architecture.md)

## Packages

- [rio.ai](../src/rio/ai/README.md): provider requests and response streams.
- [rio.coding](../src/rio/coding/README.md): providers, credentials, and project instructions.
- [rio.cli](../src/rio/cli/README.md): task startup, resume, and command dispatch.
