# Use Rio as a library

Install with `uv add rio`. Create a session, add a task, and run the loop with
any `rio.ai` provider:

```python
from pathlib import Path

import anyio

from rio.agent import PROMPT, Meta, Session, run
from rio.ai import AssistantMessage, FakeProvider


async def main() -> None:
    path = Path("session")
    session = Session.create(path, Meta(cwd=".", provider="fake", model="offline"))
    session.items.append({"user": "Say hello."})
    provider = FakeProvider([AssistantMessage(content="hello")])
    system = PROMPT.format(cwd=Path.cwd(), transcript=session.transcript)
    ok = await run(session, provider, system, print)
    print(ok, session.meta.result)


anyio.run(main)
```

`run` returns `True` when the model replies without a tool call and `False` on a
provider error. `publish` receives each item as it is appended. Reopen a session
with `Session.open(path)`.

Use `rio.coding.provider_runtime.create_model_provider` to build a configured
provider; see [providers](providers.md).
