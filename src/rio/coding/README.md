# rio.coding

`rio.coding` supplies provider configuration, credentials and project
instructions for the agent loop. Each task uses one configured provider and
model. Local model servers are started separately and configured as HTTP endpoints.

## Design principles

Follow these when changing or reviewing this package.

- **Configuration is data.** Provider names, costs, tiers and context windows live in
  the catalog. Runtime provider objects carry only request settings and auth.
- **Secrets never reach logs or the model.** Credentials stay in the credential
  store, and OAuth errors are redacted before they are surfaced.

## Configuration and services

| Module | Responsibility |
| --- | --- |
| [catalog_loader.py](catalog_loader.py), [provider_catalog.py](provider_catalog.py) | Built-in catalog and user overrides in `~/.rio/catalog.toml`. |
| [provider_config.py](provider_config.py), [thinking.py](thinking.py) | Select provider, model and supported reasoning settings. |
| [provider_runtime.py](provider_runtime.py) | Construct `rio.ai` providers with request settings and authentication. |
| [oauth.py](oauth.py) | Shared OAuth contracts: callbacks, PKCE, callback server, device polling, error redaction. |
| [oauth_anthropic.py](oauth_anthropic.py), [oauth_github_copilot.py](oauth_github_copilot.py), [oauth_openai_codex.py](oauth_openai_codex.py) | Provider login and token refresh. |
| [credentials.py](credentials.py), [oauth_registry.py](oauth_registry.py) | Store credentials and select login flows. |
| [context.py](context.py), [system_prompt.py](system_prompt.py) | Load and format project instructions. |

Runtime provider objects carry request settings. Names, costs, tiers and context
window sizes remain in the catalog, available through `effective_catalog()`.

See [providers](../../../docs/guides/providers.md) for setup. The [bundled references](data/docs/README.md)
are also available in installed packages.
