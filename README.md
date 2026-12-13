# firstline — first-line support AI

Logs go in. Errors are triaged into tickets on an internal board. A fixer agent picks
each one up, maps the codebase, diagnoses the error, fixes it in a separate worktree, and
opens a pull request with a report. **Agents never merge.** You watch all of it live.

```
 logs ──► ingest ──► triage ──────────────► board ──────► fixer ─────────────► PR + report
(files,   (multi-    cache → rules →         (tickets,     prime (codebase map)   (branch pushed,
 HTTP,     line       local model →           dedup by      → fix in worktree      PR opened by the
 demo)     events)    judge (LLM, rare)       fingerprint)  → system commits       system, never merged)
                          ▲          │
                          └─ learns ─┘   ← your corrections on the board
```

## Quick start

```powershell
uv venv; uv pip install -e ".[dev]"
.venv\Scripts\firstline serve          # http://127.0.0.1:8420
```

The default `firstline.yaml` runs the **demo**. It creates two small apps with real bugs as git
repos in `workspace/demo-repos/`, then runs their code with simulated traffic and writes the logs to
files that firstline tails. Within a minute or two you should see errors triaged, tickets created,
and the fixer working on them. Fixes land on local `firstline/T<id>-…` branches because the demo
repos have no GitHub remote.

Requirements: Python 3.12+, git, and a logged-in coding-agent CLI. Claude Code is the default and
runs on your subscription, so no API key is needed.

## Triage: Jev-style decisions, mostly without an LLM

A decision model like [Jev](https://www.startuphub.ai/news/typesafe-jev-model-kills-chat) takes text
plus closed questions and returns a choice with a probability. firstline makes that kind of
decision in tiers, cheapest first:

| Tier | What | Cost |
|---|---|---|
| **cache** | Every event is reduced to a *template* (timestamps, ids, numbers masked) and fingerprinted. A fingerprint decided once is never decided again. Repeats of one stack trace cost nothing. | free |
| **rule** | Project patterns, then **stack traces in Java, Python, Go, Rust and Node/TypeScript** (language, exception, root cause and app frame read, code/infra decided from per-language tables), then language-neutral patterns (OOM, disk full, connection refused, timeouts, DNS, TLS, deprecations…), then plain DEBUG/INFO lines. What a rule recognises but can't settle is *ambiguous* and goes straight to the judge with the rule's analysis attached. | free |
| **model** | A local discriminative classifier (hashed n-grams, online logistic regression) trained on every judge verdict and every correction you make. Once trusted, it settles lines the judge would have been asked about. | free |
| **judge** | Only new templates nothing above could settle, batched. Default: the `fast` tier of your CLI (Claude Haiku, Codex `gpt-6-luna`, Copilot Auto) on your subscription. | rare |

The header shows **no-LLM %**, the share of lines decided without the judge. Errors are also
labelled `code` (sent to the fixer) or `infra` (network, upstream, disk; shown on the board but not
auto-fixed).

### Rule packs (`firstline/triage/rulepacks/*.yaml`)

There is one YAML file per language, all data and no code:

- **`trace`:** a line-by-line state machine that recognises the language's stack traces. The
  Java, Python and Go machines are ported from Google's
  [fluent-plugin-detect-exceptions](https://rubygems.org/gems/fluent-plugin-detect-exceptions)
  (Apache 2.0). The Rust machine (both panic formats, `RUST_BACKTRACE`, anyhow `Caused by:`) and the
  Node/TypeScript machine are new here. The same machines drive multi-line assembly, so a Go panic
  or a Rust backtrace arrives as one event, attached to the log line that announced it.
- **`exception` / `frames` / `library_frames`:** how to read the exception type, the message, and
  the first frame in *your* code (frames from frameworks and the standard library are skipped). The
  ticket title comes from these, for example
  `ZeroDivisionError in average_item_price_cents (shop/pricing.py:16): integer division or modulo by zero`.
- **`kinds`:** exception types and message fragments that mark an error as `code` (send it to the
  fixer) or `infra`. For example, `NullPointerException`/`KeyError`/`nil pointer dereference`/`Option::unwrap() on None`/
  `Cannot read properties of undefined` count as code, and `SocketTimeoutException`/`ConnectionRefusedError`/
  `ECONNREFUSED`/`os error 111` count as infra.

An event is settled by rule when it is a trace logged as an error whose exception the pack knows,
or when it matches a `common.yaml` pattern that gives both a verdict and a kind. These cases are
**ambiguous** and go to the judge with a hint such as
`language=node; exception=PaymentDeclinedError; app frame=Checkout.charge (src/checkout.ts:88); kind=unknown`:

- the app's own exception types
- traces logged at WARNING or INFO, which are probably handled
- native crashes

To add your own patterns, set `triage.rule_packs: [path/to/packs/]`. A file for an existing
language extends it, and a new `language:` adds one.

No ready-made Python library classifies logs like this. The nearest options are Google's Ruby
plugin above (it detects traces but doesn't classify them, and has no Rust),
[Fluent Bit's multiline parsers](https://docs.fluentbit.io/manual/data-pipeline/filters/multiline-stacktrace)
(they join lines only), [Drain3](https://pypi.org/project/drain3/) (template mining, which the
fingerprinting already covers) and [pygrok](https://pypi.org/project/pygrok) (header field
extraction).

**Corrections:** hover a decision in the Triage panel and re-label it (ok / warn / error). This
updates the fingerprint, opens or ignores its ticket, and trains the model with extra weight.

**Swapping the judge:** `triage.judge.type: systemone` points at a SystemOne-style decision
endpoint (Jev, Microsoft Decision-1, or a self-hosted decider). This adapter is **untested against a
live server**. Its request/response mapping is in `SystemOneJudge._ask` in
`firstline/triage/judge.py`. `type: cli` runs on whichever CLI `agent:` names.

## The fixer

For each queued ticket (`firstline/fixer/runner.py`):

1. **Repo and worktree.** The project's repo (a local path, or a GitHub URL cloned into
   `workspace/repos/`) gets a fresh worktree on `firstline/T<id>-<slug>` from the base branch.
2. **Priming** (`prime.py`), modelled on AIFramework's Explore + `/prime`. A tiered map
   (`REPO_MAP.md` → `ARCHITECTURE.md` → source) stamped with the commit it describes
   (`<!-- explore-meta: sha=… -->`):
   - With no map, an explore session builds one, once per project.
   - When the map is a few files behind, it is updated incrementally. When it is far behind, the
     repo is explored again.
   - `explored_dir:` reuses an existing AIFramework Explore output instead.

   The fixer's prompt includes the map, the files changed since it was made, and the project's
   guidance files (CLAUDE.md, AGENTS.md, README…).
3. **Fix session.** The CLI is confined to the worktree. It may edit files and run tests, and is
   denied `git commit/push/merge/checkout/…`, `gh` and web tools. It writes a **report**
   (summary, error, diagnosis, fix, verification, risk) and a **result** JSON.
4. **Publish.** The *system* commits the change, pushes the branch, and opens the PR with the
   report as its body. With no `GITHUB_TOKEN`, it pushes and links the PR form instead. With no
   GitHub remote, the fix stays on a local branch. Merged or closed PRs are synced back to the board.

**Infrastructure errors go to the fixer too** (`fixer.investigate_infra`, on by default). Triage's
"infrastructure" call is based only on the log line, so it becomes a hint in the fixer's prompt
rather than a reason to skip the fix. With the code in front of it, the agent decides between two
outcomes:

- **Code change** — when the code should handle the failure better: a missing timeout, a retry with
  backoff on a safe operation, graceful degradation, or a clearer error. This goes through the
  normal PR flow.
- **No code change** — the ticket waits in *Needs you* with an operations recommendation, and
  nothing is committed. The prompt forbids swallowing errors, and forbids retrying operations that
  aren't safe to repeat, such as a payment charge without an idempotency key.

The GitHub token lives only in the server's environment. Agent sessions get a whitelisted
environment without it, so agents cannot open, approve or merge PRs. **Also turn on branch
protection for `main` on GitHub.** An agent running on your machine can still use your own git
credentials, and branch protection is the backstop for that.

### Coding-agent CLIs

Every agent (triage judge, explore, fixer, inbox chat) runs on **Claude Code, Codex CLI or
Copilot CLI** with the same tools and the same limits. One line switches all of them:

```yaml
agent: codex          # claude | codex | copilot
```

`triage.judge.provider`, `fixer.provider`, `chat.provider` and a project's `provider:` override it
per role or project, so the CLIs can be mixed.

| Agent | Gets, on every CLI | How each CLI enforces it |
| --- | --- | --- |
| Judge | no tools; answers in JSON | Claude: no allowed tools. Codex: shell off. Copilot: shell, write and URLs denied |
| Explore | reads the repo, writes only the map folder, shell held to `git ls-files` / `git log` / `wc` | Claude: `Bash(git ls-files:*)` rules. Codex: its shell is swapped for `restricted_shell.py`. Copilot: `shell(git ls-files:*)` |
| Fixer | reads and edits the worktree, any shell command except `git commit/push/merge/rebase/reset/checkout/switch/branch/remote/config` and `gh`, no web tools | Claude: deny rules. Codex: a `forbidden` rules file in the worktree's `.codex/rules` for the session (removed afterwards), sandbox with network on. Copilot: `--deny-tool=shell(git push:*)` … |
| Chat | reads the repo, writes only the project memory, no shell | Claude: `--add-dir` for the repo, Edit rules for the memory folder only. Codex: the sandbox writes only its working dir (the memory), `file_tools.py` reads the repo. Copilot: `--add-dir` plus `--deny-tool=write(<repo>)` |

**Models** are tiers, so one config works on every CLI: `fast` (triage) and `strong`
(duplicate checks).

| Tier | Claude Code | Codex CLI | Copilot CLI |
| --- | --- | --- | --- |
| `fast` | `haiku` | `gpt-6-luna` | Auto, `--auto-tier efficiency` |
| `strong` | `sonnet` | `gpt-6.1-sol` | Auto, `--auto-tier intelligence` |

A model name works too. Claude's `haiku` / `sonnet` are read as tiers on the others. Copilot
uses Auto routing because a seat may not allow any model by name.

**The GitHub token never reaches a session**, whichever CLI runs it. The server registers its value
and every session's environment drops it, including Copilot's `GITHUB_TOKEN` / `GH_TOKEN`
pass-through. Copilot then signs in with its own login (or `COPILOT_GITHUB_TOKEN`).

**Usage reporting differs:** Claude reports an estimated dollar cost, Codex reports tokens and
Copilot reports premium requests. The dashboard shows a cost only when there is one.

**Check it on your machine:** `firstline doctor` runs every agent role on each CLI and checks the
outcome on disk: the bug is fixed and its tests pass, no commit was made, the token never reached
the session, the chat agent left the repo untouched, and a follow-up resumed the conversation.

```
firstline doctor                    # claude codex copilot
firstline doctor codex --only fix   # one CLI, one probe
```

`firstline/providers/` is vendored from swarm-studio. Pi is built in as well. Any other CLI can be declared in a `providers.yaml` next to the config with no
code changes (see `firstline/providers/custom.py`):

```yaml
providers:
  aider:
    binary: aider
    prompt_delivery: file
    argv: ["{binary}", "--yes", "--message", "{prompt}"]
    parser: text
```

Then set `fixer.provider: aider` or a per-project `provider:`.

**Subscription usage:** fixer and judge sessions draw on the same plan limits as your own
interactive use. `fixer.max_concurrent` caps parallel fixes. A usage-limit failure pauses the
fixer for 15 minutes and re-queues the ticket instead of failing it.

## Grouping errors into tickets

Grouping happens in **code**, with the judge as a tie-breaker (`firstline/triage/grouping.py`).

**Rules in code.** A ticket is *one exception type raised from one function of your code*: the
innermost app frame, by file and function, without line numbers.

- **Same issue, same ticket:**
  - the same faulty line reached through another caller
  - a deploy that shifts line numbers
  - a different message (ids, amounts)
  - a change in how the trace was logged

  New log variants are attached to the existing ticket, with a "grouped" event on it.
- **Different issue, new ticket:** a different exception in the same function. The judge isn't asked.
- **Errors without a trace:** grouped by their masked text template.

**The judge decides only the ambiguous case:** the same exception type raised from different
functions. That can be one root cause (a field that is `None` for digital orders crashes two
shipping functions) or two unrelated bugs.

- **While it waits:** the new ticket sits in *checking duplicates…*, so the fixer never starts on
  a duplicate.
- **Merging:** if the judge says *same* with confidence ≥ `same_issue_threshold` (0.8), the ticket
  is merged. Its occurrences and log templates move to the existing ticket, and its inbox thread is
  archived.
- **Model:** set by `same_issue_model`, default the `strong` tier (Sonnet on Claude). In a live test Sonnet got both test
  pairs right; Haiku missed the shared root cause. The question is rare, so the stronger model
  costs little.

**Re-keying:** a signature has a version. When the rules change, existing tickets are re-keyed
at startup, and open tickets that now share a key are merged. The ticket furthest along is kept,
so a PR in review beats a new ticket.

## Inbox and project memory

**Inbox** (the *Inbox* tab, or `#inbox/<id>` deep links). Each ticket has one thread. A thread
comes back to the top, marked unread, when one of these happens:

| Message | When |
|---|---|
| **Fix ready** | The fixer opened a PR or pushed a branch. Includes the summary, root cause, tests, files, where else the bug might occur, the PR link, and the full report. |
| **Needs your attention** | The fixer couldn't fix it, or decided it isn't a bug. Includes why. |
| **Not being fixed** | The fixer read the code and decided a code change isn't the answer (the gateway is down, a quota, the network). Says why, the root cause, and **what operations should do**. The ticket waits in *Needs you* until you close it. |
| **New error** | A code error in a project with auto-fix off. |
| **Came back** | An error recurred after its ticket was closed. |
| **PR merged** | Recorded on the thread without marking it unread. |

**Talking to the agent:** every thread is also a conversation with the project's agent. It
answers as the agent that handled the ticket. It has the ticket's full history, the fix's diff
and the project memory, and it can read the repository, so "can this happen elsewhere?" gets an
actual search of the code. Follow-up messages resume the same CLI session. The agent can't change
code or the ticket; it suggests pressing **Fix** when more work is needed. It uses the
`chat:` provider and model, and defaults to the project's or fixer's.

**Project memory** (`workspace/memory/<project>/`, plain markdown, also viewable from the inbox):
- `MEMORY.md`:
  - *Learnings*: added by the fixer after every fix, one to three durable facts about the code, de-duplicated.
  - *Developer notes*: decisions and context the agent saves from your conversations.
- `INDEX.md`: every ticket the project has had.
- `tickets/T<id>.md` + `T<id>.diff`: one ticket's full history, including the error, the triage
  reasoning, the diagnosis, the report, the PR, the timeline and notes from conversations.

The fixer is primed with `MEMORY.md` and the index before every fix. A decision you tell the agent
in the inbox ("empty orders must be rejected before charging") is therefore applied by the next
fix. The agent writes only inside the memory directory; the repository is added read-only.

## Adding a real project

```yaml
projects:
  - id: my-api
    repo: https://github.com/you/my-api.git      # or a local clone path
    base_branch: main
    test_command: pytest -q
    description: Django 5 API; billing lives in billing/
    sources:
      - {type: file, path: /var/log/my-api/*.log}  # glob; follows rotation
      - {type: http}
    ignore_patterns: ["GET /healthz"]
```

Put `GITHUB_TOKEN=…` in `.env` next to the config. Use a fine-grained token with *Contents* and
*Pull requests* read/write on the repos. Set `demo.enabled: false`.

Push logs over HTTP from anything (Vector, Fluent Bit, or the app itself):

```bash
curl -X POST localhost:8420/api/ingest -H 'content-type: application/json' \
  -d '{"project": "my-api", "source": "web-1", "lines": ["2026-10-26 12:00:01 ERROR ..."]}'
```

Plain-text bodies work too: `POST /api/ingest?project=my-api&source=web-1`. JSON log lines
(`level`, `message`, `exception`/`stack` fields) are understood natively.

## Layout

```
firstline/
  ingest.py          file tailing, HTTP push, multi-line event assembly
  triage/            fingerprint.py · rules.py · model.py · judge.py · pipeline.py
  tickets.py         the board's state machine
  fixer/             runner.py · prime.py · prompts.py · git.py · github.py
  providers/         coding-agent CLI adapters (vendored from swarm-studio)
  server.py          FastAPI + WebSocket; web/ is the dashboard
  demo/              sample repos with real bugs + traffic generator
workspace/           runtime state (db, model, clones, worktrees, maps, run transcripts)
```

Tests: `.venv\Scripts\python -m pytest -q`. The fixer test drives the whole
worktree → map → fix → commit path with a fake CLI.
