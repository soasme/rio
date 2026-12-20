# 0.21.0

* feat(codemode): provide small json, os, os.path, and sys modules ([#272](https://github.com/soasme/rio/pull/272))
* feat(steer): take the session ID as the first argument of rio steer ([#271](https://github.com/soasme/rio/pull/271))
* feat(mcp): load <cwd>/.mcp.json by default; --mcp-config replaces it ([#270](https://github.com/soasme/rio/pull/270))
* docs(readme): add light/dark header and architecture visuals, comparison table, and security/verification sections ([#269](https://github.com/soasme/rio/pull/269))

# 0.20.1

* feat(evals): add codemode discipline metrics and live evaluation suite ([#268](https://github.com/soasme/rio/pull/268))
* feat(rio-web): forward rio ext run defaults (--mcp-config, -e, -a, -m, -t, --verify) ([#267](https://github.com/soasme/rio/pull/267))
* refactor(meter): move run meter out of model output into event and rio-web metadata ([#266](https://github.com/soasme/rio/pull/266))
* fix(codemode): clarify stateless runtime, hints, and RIO_SCRATCH bridge ([#265](https://github.com/soasme/rio/pull/265))

# 0.20.0

* refactor(rio-waste-check): rename rio-review to rio-waste-check ([#264](https://github.com/soasme/rio/pull/264))
* fix: parse agy stream-json events and scope rio-web sessions to cwd ([#263](https://github.com/soasme/rio/pull/263))
* fix: drop the empty run dir rio ext run leaves, and list only real sessions in rio-web ([#262](https://github.com/soasme/rio/pull/262))
* feat(ext): add rio ext enable and disable to edit config.json ([#261](https://github.com/soasme/rio/pull/261))
* fix(rio-web): show the changes pill, reopen a hidden sidebar, and keep a reconnected stream from repeating the chat ([#260](https://github.com/soasme/rio/pull/260))
* feat(rio-web): build the page from React and TypeScript, with its turn logic checked by Temporal Typing ([#259](https://github.com/soasme/rio/pull/259))
* feat(rio-web): answer first, with each turn's work folded into one line ([#258](https://github.com/soasme/rio/pull/258))

# 0.19.0

* build: require tanny 0.12.0 ([#257](https://github.com/soasme/rio/pull/257))
* test: give every test its own home so runs never reach the user's state ([#256](https://github.com/soasme/rio/pull/256))
* fix(acp): read the broker's reply when macOS refuses the half-close ([#255](https://github.com/soasme/rio/pull/255))
* feat(rio-review): record each run's calls and point out the work it wasted ([#254](https://github.com/soasme/rio/pull/254))
* feat(inbox): mark steering in tool results with a per-run key the system prompt names ([#253](https://github.com/soasme/rio/pull/253))
* feat(rio-web): show what each turn changed, and mark stopped runs ([#252](https://github.com/soasme/rio/pull/252))
* feat(rio-web): chat with Rio in a local web page ([#251](https://github.com/soasme/rio/pull/251))
* refactor(rio-subagents): rename rio-agents and model its lifecycle ([#249](https://github.com/soasme/rio/pull/249))
* feat(rio-web): add local session page plugin ([#248](https://github.com/soasme/rio/pull/248))
* feat(rio-memory): add project memory plugin with /mnt/memory ([#247](https://github.com/soasme/rio/pull/247))
* ci(publish): clear attestations before each retry ([#246](https://github.com/soasme/rio/pull/246))
* feat(rio-agents): add subagents plugin with /mnt/agents ([#245](https://github.com/soasme/rio/pull/245))
* feat(rio-sandbox): inject secrets the command never sees ([#244](https://github.com/soasme/rio/pull/244))
* ci(publish): retry PyPI upload when Sigstore fails ([#243](https://github.com/soasme/rio/pull/243))
* feat(rio-sandbox): host-filtering proxy and repo grants ([#242](https://github.com/soasme/rio/pull/242))

# 0.18.1

* feat(rio-sandbox): add OS sandbox plugin for /cmd ([#241](https://github.com/soasme/rio/pull/241))
* feat(extensions): load installed plugins by module name ([#240](https://github.com/soasme/rio/pull/240))

# 0.18.0

* feat(cmd): stream /cmd jobs into the inbox with ctl notify ([#239](https://github.com/soasme/rio/pull/239))
* feat(run): add --verify completion gate ([#238](https://github.com/soasme/rio/pull/238))
* feat(run): resume an earlier run with rio run --resume ([#237](https://github.com/soasme/rio/pull/237))
* feat(watchdog): stop an agent CLI that makes no progress ([#236](https://github.com/soasme/rio/pull/236))
* feat(meter): show context, tokens, cost, and elapsed time after each python call ([#235](https://github.com/soasme/rio/pull/235))

# 0.17.1

* feat(cli): pin live top status bar and add rio session history inspector ([#234](https://github.com/soasme/rio/pull/234))
* feat(cli): add pluggable extension CLI UI and refine cost/duration footer ([#233](https://github.com/soasme/rio/pull/233))

# 0.17.0

* feat(cli): add explicit --mcp-config PATH option across CLI, ACP, and SDK ([#232](https://github.com/soasme/rio/pull/232))

# 0.16.0

* feat(cli): make human final output customizable with session | tokens | cost default ([#231](https://github.com/soasme/rio/pull/231))
* feat(cli): add ephemeral thinking progress block for human rio run ([#230](https://github.com/soasme/rio/pull/230))
* feat: add pluggable OAFS execution backends and Pi-inspired runtime upgrades ([#229](https://github.com/soasme/rio/pull/229))
* feat: add stable Python library API and --format=json|compact output ([#228](https://github.com/soasme/rio/pull/228))

# 0.15.0

* fix(evals): read run metrics from the XDG state dir ([#227](https://github.com/soasme/rio/pull/227))
* docs: update examples and site content for the Plan 9 tree and XDG paths ([#226](https://github.com/soasme/rio/pull/226))
* feat(config): follow XDG Base Directory layout ([#225](https://github.com/soasme/rio/pull/225))
* refactor(oafs)!: align the tree with Plan 9 and Inferno, drop custom namespaces ([#224](https://github.com/soasme/rio/pull/224))
* docs: state what net_policy covers, fix stale claims ([#214](https://github.com/soasme/rio/pull/214))
* fix: codex MCP env, broker recursion, OAuth loopback aliases, exec decoding, duplicate extensions ([#223](https://github.com/soasme/rio/pull/223))
* refactor(hooks): run shell hooks as the built-in shell_hooks extension ([#216](https://github.com/soasme/rio/pull/216))
* fix(skills): per-skill limits, verbatim frontmatter, size checks, digest cache ([#213](https://github.com/soasme/rio/pull/213))
* fix(mcp): discard the rest of an oversized stdin message ([#212](https://github.com/soasme/rio/pull/212))
* refactor(snapshots): store snapshots as git refs, honour .gitignore, prune old ([#209](https://github.com/soasme/rio/pull/209))
* fix(acp): session/close, idle eviction, boolean option gating, lock-based run liveness ([#211](https://github.com/soasme/rio/pull/211))
* refactor(steer)!: one steering method per protocol ([#208](https://github.com/soasme/rio/pull/208))
* refactor(inbox): store events in a Maildir under the run dir ([#207](https://github.com/soasme/rio/pull/207))
* fix(mcp)!: client-only tasks, fail-fast polling, routing headers, call-scoped timeouts ([#218](https://github.com/soasme/rio/pull/218))
* fix: ACP backpressure, safe launch-file staging, MCP HTTP sessions, version negotiation ([#206](https://github.com/soasme/rio/pull/206))
* fix: literal snapshot pathspecs, OAuth re-auth, MCP reconnect, env filter false positives ([#205](https://github.com/soasme/rio/pull/205))
* fix: bound blocking OAFS reads by timeout_s, honour MCP cancellation, terminate gracefully ([#204](https://github.com/soasme/rio/pull/204))

# 0.14.0

* fix(docs): wrap wide tables in scrollable container so they never overlap right TOC
* chore: switch type checker from mypy to ty
* docs: adopt Pi-style flat docs structure, add skills/steering/sdk guides and examples
* refactor: replace pydantic with stdlib dataclasses and move temporal-typing to dev deps
* feat(oafs)!: formalize tool-agnostic Plan 9 Open Agent File System v1 at root /
* feat(vfs): expose Plan 9 /rio/net/ networking interface (tcp, udp, tls, cs, dns)
* feat(vfs): expose Plan 9 /rio/proc/ process inspection and control interface

# 0.13.1

* fix(evals): include docs/ in eval Docker build context for wheel force-include

# 0.13.0

* chore(verify): tighten models, formal specs, static analysis, invariants, and unified make check gate
* refactor: fix shell-hook coupling, ACP flag isolation, VFS reuse, and broker/CLI cleanup
* fix(security): harden symlink boundaries, OAuth/HTTP redirects, env scrubbing, and inbox/skill checks
* refactor: simplify config loading, hook dispatch, launch staging, and ACP broker
* feat(acp): expose agent, model, thinking, snapshot, and extension configOptions
* feat(vfs): expose bundled Rio documentation under read-only /rio/docs/
* docs: tighten protocol, Extension API v1, CLI, and configuration specifications
* feat(extensions): add stable Extension API v1 for workflows, tools, VFS, and lifecycle hooks
* feat(inbox): add live MCP event client and human/agent steering protocol

# 0.12.0

* feat(ergonomics): add user-only lifecycle hooks and git-safe workspace snapshots
* feat(acp): stream live tool updates, add CLI PATH fallback, and test ACP SDK conformance
* feat(security)!: drop repo .mcp.json, filter cmd env secrets, and broker ACP MCP over Unix socket
* feat(vfs): add asynchronous /rio/cmd/ command requests via open()
* feat!: expose /rio/ progressive disclosure and MCP RPC via builtin open()
* docs: remove Freehand references
* docs: add static documentation site and gh-pages deployment
* feat(mcp): implement ext-auth, ext-tasks, and ext-skills extensions
* feat!: replace bash with Small Python codemode, add MCP client and ACP v1 server
* docs: remove stale pre-refactor references

# 0.11.0

* fix(evals): drop stale expected_terminal from case files
* Update tests.yml
* feat: model agent behavior with temporal-typing
* refactor!: drive agent CLIs and serve bash over MCP
* refactor!: rebuild rio as a Freehand-style agent
* chore(deps): bump small-python to 0.9.0 ([#203](https://github.com/soasme/rio/pull/203))
* chore(deps): bump small-python to 0.6.0 ([#202](https://github.com/soasme/rio/pull/202))

# 0.10.0

* fix(coding): tell the model /tmp is deleted after each code cell ([#201](https://github.com/soasme/rio/pull/201))
* fix(evals): grade submissions that break test collection as incorrect ([#200](https://github.com/soasme/rio/pull/200))
* feat(coding): support private_key_jwt for MCP client credentials ([#198](https://github.com/soasme/rio/pull/198))
* fix(coding): steer imports in code cells to cmd scripts ([#199](https://github.com/soasme/rio/pull/199))
* feat(coding): authenticate MCP servers with OAuth client credentials ([#197](https://github.com/soasme/rio/pull/197))
* feat(coding): call MCP tools from code cells ([#196](https://github.com/soasme/rio/pull/196))
* feat(coding): run code cells in small-python with builtins only ([#195](https://github.com/soasme/rio/pull/195))
* fix(agent)!: keep the cached prompt prefix across Cell edits ([#193](https://github.com/soasme/rio/pull/193))
* chore(deps): bump certifi from 2026.7.22 to 2026.10.19 ([#192](https://github.com/soasme/rio/pull/192))
* fix(cli): stream cell code and Python output as they are produced ([#191](https://github.com/soasme/rio/pull/191))
* chore(deps): bump pillow from 12.3.0 to 13.0.0 ([#190](https://github.com/soasme/rio/pull/190))

# 0.9.2

* fix(evals): isolate grading and expand validated scenario coverage ([#189](https://github.com/soasme/rio/pull/189))
* fix(agent): bound whole inbox observations and reserve the oldest message ([#184](https://github.com/soasme/rio/pull/184))
* refactor: use Pydantic records and enforce Python typing ([#187](https://github.com/soasme/rio/pull/187))
* fix(coding): resolve model endpoint once and give retries one owner ([#186](https://github.com/soasme/rio/pull/186))
* fix(coding): bound Cell output memory and log disk use ([#185](https://github.com/soasme/rio/pull/185))
* docs: add design principles to package READMEs ([#183](https://github.com/soasme/rio/pull/183))
* refactor(agent): split context fitting out of prepare_turn ([#182](https://github.com/soasme/rio/pull/182))
* fix(agent): decode string-encoded step ops and reject same-step conclusions ([#181](https://github.com/soasme/rio/pull/181))
* refactor(ai): share provider client lifecycle in HTTPProvider ([#180](https://github.com/soasme/rio/pull/180))
* refactor(coding)!: select providers by api, drop provider kind ([#179](https://github.com/soasme/rio/pull/179))
* refactor: share chat tool-call parsing and drop stale catalog shims ([#178](https://github.com/soasme/rio/pull/178))
* refactor(ai): make providers a single request with a final message ([#177](https://github.com/soasme/rio/pull/177))
* feat(release): add optional bundled model refresh ([#176](https://github.com/soasme/rio/pull/176))
* fix(agent): preserve stable state prompt prefix ([#175](https://github.com/soasme/rio/pull/175))
* refactor(coding): declare provider quirks in the catalog ([#174](https://github.com/soasme/rio/pull/174))
* refactor(coding): simplify process owner execution ([#173](https://github.com/soasme/rio/pull/173))
* fix(coding): remove unused provider configuration paths ([#172](https://github.com/soasme/rio/pull/172))

# 0.9.1

* fix(coding): keep uv run from re-syncing the active venv ([#171](https://github.com/soasme/rio/pull/171))
* fix(agent): fit runtime output into context instead of stopping the run ([#170](https://github.com/soasme/rio/pull/170))
* fix(agent): retry provider failures on their own budget ([#169](https://github.com/soasme/rio/pull/169))
* fix(agent): keep the live projection a fold of journal events ([#168](https://github.com/soasme/rio/pull/168))
* refactor(agent): remove dead journal shim and tidy small definitions ([#167](https://github.com/soasme/rio/pull/167))
* refactor(agent)!: move controls from notes to a control op ([#166](https://github.com/soasme/rio/pull/166))
* refactor(agent): declare note roles once in a role table ([#165](https://github.com/soasme/rio/pull/165))
* refactor: simplify agent terminology and action names ([#163](https://github.com/soasme/rio/pull/163))
* fix(agent): commit prepared turn state explicitly ([#164](https://github.com/soasme/rio/pull/164))
* refactor(agent): split turn admission from runtime ledger ([#162](https://github.com/soasme/rio/pull/162))
* refactor(agent)!: move process records and argv config out of rio.agent ([#161](https://github.com/soasme/rio/pull/161))
* fix(agent): distinguish intentional run stops from value errors ([#160](https://github.com/soasme/rio/pull/160))
* refactor(agent)!: keep rio.agent environment agnostic ([#159](https://github.com/soasme/rio/pull/159))
* refactor(coding)!: consolidate shared OAuth code and trim credential API ([#158](https://github.com/soasme/rio/pull/158))
* refactor(ai)!: drop unset config options and name shared defaults neutrally ([#157](https://github.com/soasme/rio/pull/157))
* refactor(cli)!: move terminal rendering into cli and tidy owner control flow ([#156](https://github.com/soasme/rio/pull/156))
* refactor(coding)!: remove unused catalog and OAuth layers ([#155](https://github.com/soasme/rio/pull/155))
* fix: protect credentials and preserve stream/session integrity ([#153](https://github.com/soasme/rio/pull/153))
* refactor(ai)!: remove unused layers and share provider request handling ([#154](https://github.com/soasme/rio/pull/154))
* refactor(agent)!: trim state and standardize output tails ([#152](https://github.com/soasme/rio/pull/152))
* fix(cli): require subcommands and simplify login ([#151](https://github.com/soasme/rio/pull/151))

# 0.9.0

* refactor!: split run loop, record metrics at run end, define providers only in catalog ([#150](https://github.com/soasme/rio/pull/150))
* refactor(coding)!: remove unused MCP integration ([#149](https://github.com/soasme/rio/pull/149))
* docs: describe current runtime and package boundaries ([#148](https://github.com/soasme/rio/pull/148))
* fix(cli)!: complete one-shot cleanup and terminal replay ([#147](https://github.com/soasme/rio/pull/147))
* refactor(coding)!: remove extensions and local backend management ([#146](https://github.com/soasme/rio/pull/146))
* refactor(cli)!: resolve run providers only from the catalog ([#145](https://github.com/soasme/rio/pull/145))
* fix(agent): centralize event writes in Session ([#144](https://github.com/soasme/rio/pull/144))
* refactor(agent): type session state shapes ([#143](https://github.com/soasme/rio/pull/143))
* refactor(agent): wait on events instead of polling in run loop ([#142](https://github.com/soasme/rio/pull/142))
* feat(agent)!: address cells by id in step ([#141](https://github.com/soasme/rio/pull/141))
* refactor(coding): define provider helpers once and collapse merge logic ([#140](https://github.com/soasme/rio/pull/140))
* refactor(ai): share provider retry loop and honor Retry-After ([#139](https://github.com/soasme/rio/pull/139))
* refactor: remove legacy coding-agent code ([#138](https://github.com/soasme/rio/pull/138))
* refactor(agent): move code and cmd cells into rio.coding ([#137](https://github.com/soasme/rio/pull/137))
* fix(agent): wake the model once after queued work drains ([#136](https://github.com/soasme/rio/pull/136))
* fix(agent): keep the tail of long cell output and save the full output ([#135](https://github.com/soasme/rio/pull/135))

# 0.8.2

* feat(cli): report program status via OSC 7501 ([#133](https://github.com/soasme/rio/pull/133))
* fix(agent): explain repeated cell operation rejections ([#132](https://github.com/soasme/rio/pull/132))
* fix(agent): explain stale predecessor rejections ([#131](https://github.com/soasme/rio/pull/131))
* fix(agent): explain out-of-range cell index rejections ([#130](https://github.com/soasme/rio/pull/130))

# 0.8.1

* fix(cli): restore code, notes, and output in durable transcripts ([#127](https://github.com/soasme/rio/pull/127))
* feat(agent): add cmd cell kind for direct argv execution ([#129](https://github.com/soasme/rio/pull/129))
* feat(cli): load AGENTS.md into the system prompt ([#128](https://github.com/soasme/rio/pull/128))

# 0.8.0

* chore: update vendor bundled models catalog ([#126](https://github.com/soasme/rio/pull/126))
* feat(agent)!: implement durable state as the only runtime ([#125](https://github.com/soasme/rio/pull/125))
* feat(ai): rio.ai module enhancement ([#123](https://github.com/soasme/rio/pull/123))

# 0.7.1

* feat(agent): manage every cell each step; recall removed cells from the journal ([#122](https://github.com/soasme/rio/pull/122))
* docs: update readme
* test(coding): decouple catalog tests from models.dev snapshot ([#121](https://github.com/soasme/rio/pull/121))
* feat(coding): support MCP servers ([#119](https://github.com/soasme/rio/pull/119))
* feat(agent): isolate each session kernel in a private venv ([#118](https://github.com/soasme/rio/pull/118))
* feat(coding): add SQLite session storage ([#117](https://github.com/soasme/rio/pull/117))
* refactor(agent): move spec definitions to rio.agent.spec ([#116](https://github.com/soasme/rio/pull/116))

# 0.7.0

* feat(evals): add SWE-bench Verified cases ([#113](https://github.com/soasme/rio/pull/113))
* fix(cli): do not crash on long task text ([#114](https://github.com/soasme/rio/pull/114))
* fix(agent): do not end the run on a blank reply ([#112](https://github.com/soasme/rio/pull/112))
* feat: add basic coding evals ([#103](https://github.com/soasme/rio/pull/103))
* feat(agent)!: replace SKILL.state with a notebook-context CLM loop ([#111](https://github.com/soasme/rio/pull/111))
* fix(coding): stop echoing file content for read/edit/write in console ([#110](https://github.com/soasme/rio/pull/110))
* revert(coding): bring back the respond action ([#109](https://github.com/soasme/rio/pull/109))

# 0.6.3

* refactor(coding): remove codemode ([#108](https://github.com/soasme/rio/pull/108))

# 0.6.2

* fix: Session ID must be printed as the first line ([#105](https://github.com/soasme/rio/pull/105))
* feat(coding): expose codemode by default ([#107](https://github.com/soasme/rio/pull/107))
* fix: omit Authorization header when api_key is not set ([#104](https://github.com/soasme/rio/pull/104))

# 0.6.1

* neat: ruff fix
* neat: vendor model update
* feat(coding): finish on final action text ([#102](https://github.com/soasme/rio/pull/102))
* feat(coding): add codemode tool backed by pydantic-monty ([#101](https://github.com/soasme/rio/pull/101))
* feat(cli): add colored dot indicator for session status ([#98](https://github.com/soasme/rio/pull/98))
* fix(catalog): allow minimal provider entries and blank API keys ([#100](https://github.com/soasme/rio/pull/100))
* fix(coding): respond should come with message
* docs: add a lean verification rule to agents.md
* docs(guides): add library usage documentation ([#99](https://github.com/soasme/rio/pull/99))

# 0.6.0

* feat(agent): append state patches to history ([#97](https://github.com/soasme/rio/pull/97))
* test(coding): model core behavior in Lean ([#96](https://github.com/soasme/rio/pull/96))
* test(agent): verify loop transitions in Lean ([#94](https://github.com/soasme/rio/pull/94))
* chore: add release bump script ([#93](https://github.com/soasme/rio/pull/93))
* fix(coding): require path for read/write/edit, drop batch files mode ([#92](https://github.com/soasme/rio/pull/92))
* feat(cli): add rio version command ([#91](https://github.com/soasme/rio/pull/91))
* docs: add documentation structure ([#90](https://github.com/soasme/rio/pull/90))

# 0.5.0

* feat(cli): use argparse output modes ([#89](https://github.com/soasme/rio/pull/89))
* fix(cli): stop blaming --cwd for unrelated run errors ([#88](https://github.com/soasme/rio/pull/88))
* feat: refresh vendor catalog ([#87](https://github.com/soasme/rio/pull/87))

# 0.4.5

* feat(coding): retain providers json config ([#86](https://github.com/soasme/rio/pull/86))
* feat: add run login and resume commands ([#85](https://github.com/soasme/rio/pull/85))
* docs: fix usage to use uv tool install ([#84](https://github.com/soasme/rio/pull/84))
* fix(ai): request strict JSON-schema tool calling from providers that support it ([#84](https://github.com/soasme/rio/pull/84))

# 0.4.4

* fix(coding): reject empty or placeholder-stub respond messages ([#83](https://github.com/soasme/rio/pull/83))
* fix(cli): drop unused mode param breaking thinking level ([#82](https://github.com/soasme/rio/pull/82))
* refactor(cli): make coding runs one-shot ([#81](https://github.com/soasme/rio/pull/81))
* fix(agent): downgrade user messages back to plain observations ([#80](https://github.com/soasme/rio/pull/80))

# 0.4.3

* refactor: consolidate rio_agent/rio_ai/rio_coding/rio_tui into one rio package ([#78](https://github.com/soasme/rio/pull/78))
* feat(coding): add /fork to branch a new session from the live state ([#76](https://github.com/soasme/rio/pull/76))
* feat(coding): support batch reads via read.arguments.files ([#74](https://github.com/soasme/rio/pull/74))

# 0.4.2

* fix(tui): offer every backend slash command in the `/` popover ([#70](https://github.com/soasme/rio/pull/70))
* feat(state): keep file contents in the execution state ([#69](https://github.com/soasme/rio/pull/69))
* fix(coding): state the single-file contract in the read tool description ([#68](https://github.com/soasme/rio/pull/68))
* feat(coding): journal step reasoning as a non-resumable session entry ([#67](https://github.com/soasme/rio/pull/67))
* fix(tui): label tool blocks with the resolved target when the model uses an argument alias ([#66](https://github.com/soasme/rio/pull/66))
* feat(tui): replace inherited emoji icons with ascii markers ([#64](https://github.com/soasme/rio/pull/64))

# 0.4.1

* feat(tui): derive hotkeys, palette, and /help from one command table ([#57](https://github.com/soasme/rio/pull/57))
* feat(coding): invoke skills as /<skill-name> <prompt> ([#56](https://github.com/soasme/rio/pull/56))
* fix(agent): recover from a step call truncated at the output limit ([#55](https://github.com/soasme/rio/pull/55))
* ci(coding): vendor bundled models. ([#54](https://github.com/soasme/rio/pull/54))
* feat(tui): disable footer. ([#53](https://github.com/soasme/rio/pull/53))
* neat(tui): refactor rio_tui.widgets.* to rio_tui.widget_*. ([#51](https://github.com/soasme/rio/pull/51))
* fix(tui): read failed due to llm not honoring spec. ([#49](https://github.com/soasme/rio/pull/49))

# 0.4.0

Debut of these four modules:

* `rio_ai` is ported from `tau`.
* `rio_agent` is a fresh implementation of `SKILL.state` paper.
* `rio_coding` is a coding agent harness.
* `rio_tui` is a coding agent terminal interface.

