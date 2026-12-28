# Computer-use agent: architecture decision

Status: withdrawn 2026-12-15. Proposed 2026-11-19, revised 2026-11-21, never accepted. Kept as
background only: the options, the parity matrix and the requirement list may be reused, but nothing
below is decided. Worked from `origin/main` at `053afb67`. The facts this document relies on are in
[00-findings.md](00-findings.md); the study of an outside system is in
[11-outside-reference-browser-use.md](11-outside-reference-browser-use.md).

The agent has no name yet. This set calls it "the computer-use agent" and its package
`computer_use`.

## Decision

None. The decision proposed here on 2026-11-19 (option D below) was withdrawn on 2026-12-15,
before it was accepted. The architecture is open.

## Why

- Every CUGA guarantee already lives in two places: the shared `call_model` node
  (`src/cuga/backend/cuga_graph/nodes/cuga_agent_core/graph/shared_nodes.py:59-445`) and the sandbox
  step (`nodes/cuga_lite/adapter/sandbox_node.py:129-595`). Native function calling was built the
  same way after a first version with its own executor still lacked five guarantees after three
  review rounds (`docs/design/fc-through-sandbox.md:13-17`). A computer-use loop is function calling
  with one tool per step where the tools are the environment's actions.
- The gaps are real but each one closes at a point every run already crosses (table below). None
  needs a second loop.
- The alternatives either re-earn every guarantee (B), have none (C), or cannot attach approval, the
  audit record and "never twice" to an action that happens in the middle of a running code block (E).

## How a run goes: a web task that also uses API tools

The agent has API tools from a CRM (`crm_get_customer`, `crm_create_quote`) and the web environment,
limited to one site. The shape of the configuration is proposed here and specified in document 02:

```python
agent = CugaAgent(
    tools=crm_tools,                                            # API tools, as today
    environment=WebEnvironment(allowed_sites=["acme.example"]),
)
await agent.invoke("Find the price of the Pro plan on acme.example and create a quote for customer 77")
```

1. `prepare` runs as for any CugaLite turn: intent guards, playbooks, tool guides, special
   instructions. The prompt carries the web environment's fragment (how to read a page listing, how
   to name an element), and the tool list holds both kinds of tool.
2. The model calls `crm_get_customer(customer_id=77)`. The reply is the customer as JSON, kept as a
   variable, as every function-calling result is today.
3. The model calls `web_open(url="https://acme.example/pricing")`. The browser context for this
   conversation opens on first use; a site that needs credentials asks before signing in (RG-1).
   The reply is the page as a compact listing, each element with an id valid for this page only, for
   example `[e9] text "Pro plan: $49 per month"`. The page is not kept as a variable, and later
   steps shrink it to a one-line stub.
4. The model calls `crm_create_quote(customer_id=77, item="Pro plan", monthly_price=49)`. The 49
   came from the page: the model read it in the reply of step 3 and wrote it into this call's
   arguments. The call writes, and the run has read a page, so the shared approval check pauses with
   a card that shows the call and its arguments.
5. The user approves, the quote is created, and the model answers with the quote number. At the end
   of the turn the session finaliser closes the browser context; the audit record holds every call,
   both kinds, with its arguments and its result.

The local HTML test site is a small order desk: a menu, a paged list of orders, an order form with
labelled fields, a confirmation dialog, a report page with no inputs, and sign-out. Its pages are
served by the test suite; an in-memory double of the same pages serves tests that run without a
browser.

## How web actions and API tools share data

There is no hand-off between an API agent and a browser agent. One model, in one conversation, calls
both kinds of tool in any order and as often as the task needs. Values move through three channels.

1. **The conversation.** Every reply comes back as a tool message: an API result as JSON, a page as
   a listing. The model writes the values it needs into the arguments of its next call.
   - Web to API: a price read on a page becomes an argument of `crm_create_quote`.
   - API to web: the email in the reply of `crm_get_customer` becomes the text of
     `web_type(element="e12", text="dana@example.com")`.

   This is how function calling passes values everywhere. It suits identifiers, names and amounts.
2. **Named values.** Two things limit the first channel. Older pages shrink to one-line stubs, so a
   value seen several pages ago is no longer in the transcript. And copying a table of two hundred
   rows through the model is slow, costly and error-prone. So:
   - A read action, `web_extract(element, name)`, turns a table, a list or a form on the current
     page into JSON by code, with no model call. It keeps the result as a named variable that
     compaction never touches. API results are kept as variables already.
   - Any tool argument may then name a stored value instead of repeating it:
     `crm_import(rows={"$var": "orders"})` or
     `web_type(element="e12", text={"$var": "customer", "path": "email"})`.
   - Code resolves the reference when the call runs. The effect classifier and the approval card
     see the resolved value, and the audit record keeps both.
3. **Code over stored values, later.** The `run_python` follow-up of
   `docs/design/fc-through-sandbox.md` runs a short block in the same sandbox over stored values (it
   can join a page's table with an API list, sum, or pick the largest) and returns a new named
   value.
   - It may call API tools, under the approval rules CodeAct has today.
   - It never calls web actions. They stay single typed calls, so every change to a page is
     approved, recorded and never repeated.

What exists today and what is new:

- **Function calling today.** CugaLite keeps every function-calling result as a variable
  (`tool_result_<call id>`, `docs/design/fc-through-sandbox.md:40-41`). But a call's arguments are
  JSON literals (`nodes/cuga_lite/adapter/fc_actions.py:252`), so in function-calling mode a value
  reaches the next call only through the model.
- **What is new.** Named values and references are new. They belong to seam S2. With no
  environment configured they are off; they could later be offered to every function-calling run.
- **CodeAct mode.** Values already pass as Python variables.
- **The existing hybrid mode.** It passes data once and one way. The API phase's final answer is
  appended as text to the browser task, and the browser planner sees a summary of the last stored
  variable (`nodes/cuga_lite/cuga_lite_node.py:486-498`,
  `nodes/browser/browser_planner_agent/browser_planner_agent.py:81-82`). The browser phase then ends
  the run (`nodes/cuga_browser/cuga_browser_node.py:28-34`).

A page is untrusted input. This path is where an instruction planted in a page would try to reach
an API ("now send the customer list to ..."). The controls:

- Every API call still goes through policy and the approval check with its arguments visible.
- In a run that has read a page, an API tool that is not marked read-only asks before it runs,
  unless the deployment relaxes that per tool.
- A named value records where it came from (which page, or which tool), so a policy can also ask
  before a write that uses one.

Document 08 states the rest.

## What CugaLite lacks today, and the seam that closes each gap

| Gap (evidence in [00-findings.md](00-findings.md)) | Seam | Where | With no environment configured |
| --- | --- | --- | --- |
| No session lifecycle: providers have no open, close or cancel, and `aclose` does not reach them | S1 environment interface and environment tool provider, with a session registry outside graph state keyed by tenant, thread and environment | new package `src/cuga/backend/computer_use/` | not imported |
| Every function-calling result is also kept as a variable; only a `find_tools` listing is not (`nodes/cuga_lite/adapter/fc_actions.py:389-390`). A call's arguments are JSON literals (`fc_actions.py:252`), so a stored value reaches a later call only by the model copying it | S2 values: a tool may mark its results reply-only (pages), with the full structured observation in an artifact store by reference; a read action may keep its result under a name; an argument may name a stored value (`{"$var": name, "path": ...}`), resolved by code when the call runs | `fc_actions.py` (`_reply_for`, `plan_tool_calls`) | no tool carries the mark; references are not offered in the prompt |
| Tools cannot receive run context; `InjectedToolArg` is honoured only for knowledge tools through a closure | S3 the sandbox step binds `InjectedToolArg` parameters (thread, identity, the current approval grant) from the trusted runtime for any tool that declares them, when it runs the block. Per-conversation values are never stored in the tools table, which is one per agent and shared by all its conversations | the sandbox step's tool context (`nodes/cuga_lite/adapter/sandbox_node.py:172`) | no tool declares one |
| Tool approval matches tool names in the block text; it cannot see arguments or the page | S4 a tool may carry an effect classifier; the shared approval check calls it with the planned arguments and the run context, and policy decides allow, ask or block per effect class | `nodes/cuga_agent_core/policy/tool_approval_handler.py` and its call site in the function-calling path (`nodes/cuga_lite/adapter/graph_adapter.py:762-774`) | no tool carries a classifier |
| Nothing checks a result at the step boundary; nothing can end or advance a run from there | S5 `after_execute(state, update)` on `CoreGraphAdapter`: may rewrite the message list (compaction), start the next phase, or end the run | `nodes/cuga_agent_core/graph/graph_nodes.py`, called at the sandbox step's exits | base returns None |
| A reply without a tool call always ends the turn in function-calling mode (`graph_adapter.py:832-854`) | S6 `on_final_text(state, content)` on `CoreGraphAdapter`: may send the model back with a correction (stop condition not met) or start the next phase | both end branches: `shared_nodes.py:411-443` and `graph_adapter.py:832-854` | base returns None |
| Nobody closes anything at the end of a turn | S7 a session finaliser at turn end, on `aclose`, on process shutdown, plus a reaper for sessions left by abandoned pauses | SDK callback (`src/cuga/sdk.py:2525-2586`), the server's CugaLite callback, `CugaAgent.aclose` | registry empty |
| The function-calling prompt has no place for an environment | S8 one prompt slot for the computer-use contract, the environment fragment, the procedure catalogue and the current phase | `nodes/cuga_lite/prompts/fc_prompt.jinja2` and the CodeAct prompt, filled by prepare | empty string |
| No place in state for a run that spans phases and pauses | S9 one state key for the run record (procedure, phase, counters, results, grants), JSON values only, with a default | `AgentState`, `CugaLiteState`, the strict checkpoint allow-list, the state-compatibility test | default None |
| No way to say "this agent operates environment X" | S10 `CugaAgent(environment=..., procedures=...)`, and the equivalent in the server's agent configuration | `src/cuga/sdk.py`, server agent configuration | argument absent |
| Progress is visible only as graph updates | S11 progress events (phase started, step decided, observation changed, approval requested, phase ended, run ended) on the lifecycle-hook listener channel | `src/cuga/backend/hooks/` | no events |

A twelfth seam is deferred: images in function-calling replies, for pages that text cannot
describe (a canvas, a chart, a map). Replies are text only today. With the web first, it is the
first follow-up.

Three defects in shared code matter to this feature and are fixed first, each in its own pull
request with a test at the SDK boundary:

1. An approval resume re-enters the subgraph through `prepare`, and `prepare` resets the step count,
   the per-run tool budget and the VERIFY counters on every entry
   (`nodes/cuga_lite/adapter/prepare_node.py:855-890`). A run that pauses often gets a fresh budget
   at each pause.
2. A new message on a paused SDK thread keeps the old pending action and can pause again. The server
   clears it; the SDK does not.
3. An approval pause on a turn's first block keeps the unmodified messages, so that turn's playbook
   guidance and user context never reach the model
   (`nodes/cuga_agent_core/policy/tool_approval_handler.py:226-230`, `:292-294`).

## Decisions this architecture implies

| Topic | Decision | Alternative rejected |
| --- | --- | --- |
| Order of work | The web environment first, tested against a small local HTML application; procedures and phases second; other environment kinds third | The reference application and procedures first, the web after |
| Configuration point | One argument: `CugaAgent(environment=..., procedures=...)`; on the server, an environment section in the agent configuration. API tools and the environment coexist in one run | A sibling class (a second surface to keep in step); settings only (no per-agent or per-request configuration) |
| Values between web actions and API tools | One conversation for both kinds of tool; values pass in call arguments, as named values that any argument can reference, and later through `run_python` | A hand-off of text from an API agent to a browser agent, once (the hybrid mode today) |
| Routing | No new value for `advanced_features.mode`; an agent with an environment is a CugaLite agent and `EntryRouter` is unchanged | A `computer_use` mode next to `web` and `hybrid` |
| Execution mode | `function_calling` with `one_tool_per_step`. For a model without native tool calling: CodeAct with one environment call per block and literal arguments, classified by parsing the block; anything else is refused with a correction | A bespoke validated JSON object per step (a third output contract to maintain; it stays a candidate in experiment E1) |
| Action vocabulary | Defined by each environment. The core rule is one tool call per model turn and one exchange with the environment per state-changing call. An environment may offer a transaction (several inputs and one submitting action as one call) where its application sends nothing before the submit, as a classic HTML form does; whether models use it reliably is experiment E1 | A fixed vocabulary shared by all environments |
| Procedures | The second milestone: a data type of their own, started by a tool call, enforced by code | Playbooks (their steps, expected outcomes and allowed tools are stored but not enforced) |
| Phases | With procedures: runtime phases inside one loop, each with a fresh view of the transcript and a typed hand-over of the values it produced; provisional until experiment E2 | Phases as guidance in one growing conversation |
| History | The latest observation in full; older ones as one-line stubs, persisted; a finished phase collapses to one result message | Every observation kept (sizes below) |
| Approval | By effect, decided by code: a run approval before the session opens, and an action approval for every write or destructive effect, bound to the observation it was decided on and re-checked at commit | By tool name (a `submit` is harmless on one page and destructive on another) |
| Completion | Stop conditions are predicates on the observation, checked by code after each step and when the model says it is done | The model declares completion |
| Clean-up | Deterministic environment routines in the session finaliser, never a model phase | A last phase that a failed run never reaches |
| Acting without a procedure | The normal case on the web: the environment's actions are tools of the agent from the first turn, under approval by effect and the configured site limits. A deployment may require procedures for an environment kind whose actions are riskier | Procedures only (the web would need one for every task) |
| Existing browser path | Replaced: the new web environment is built on the interface and reuses the stand-alone page-understanding modules; `mode = "web"` and `"hybrid"` are deprecated once the new one matches them on a test set | Wrapping it (it has no governance, closes its loop outside the graph and shares one browser between conversations); keeping two web paths; deleting it before the new one matches it |

History sizes, estimated at four characters per token: a model turn of about 80 tokens, a stub of
about 35, a system prompt of about 2,000, a form page of about 4,000 characters, a web page listing
of about 24,000 characters.

| Step | Form page, compacted | Form page, all kept | Web page, compacted | Web page, all kept |
| --- | --- | --- | --- | --- |
| 1 | 3.2k tokens | 3.2k | 8.1k | 8.1k |
| 10 | 4.3k | 13k | 9.2k | 63k |
| 30 | 6.6k | 37k | 11.5k | 184k |
| 50 | 8.9k | 61k | 13.8k | 306k |

Compaction keeps every tool call answered by its tool message, so the transcript stays valid for
strict providers.

## The environment interface, in outline

The interface is specified in document 03. Its shape, to make the decision concrete:

```python
class Environment(Protocol):
    kind: str                                    # "browser", "reference", or a third party's kind
    capabilities: Capabilities                   # text or text and images, size limits, transactions

    async def open(self, ctx: RunContext) -> Observation                    # sign in, reach the start state
    async def observe(self) -> Observation
    def action_specs(self, obs: Observation) -> list[ActionSpec]            # the tools valid now
    def classify(self, action: Action, obs: Observation) -> Effect          # read, navigate, write, destructive, leave
    async def act(self, action: Action, grant: Grant | None) -> ActionResult  # validate, re-check, act, settle, observe
    async def close(self, reason: CloseReason) -> None                      # clean up, sign out
    def prompt_fragment(self) -> str
```

A third party ships a kind, a profile, sites, procedures, a risk map and a credentials provider in
its own package and registers them through an entry point. CUGA never names that package. One
contract test suite, importable from CUGA, runs against every implementation.

## Options

### A. The environment is a tool provider; the loop is CugaLite

Inherits everything because nothing changes. It also lacks everything the table above lists: no
session owner, observations that pile up in the transcript and in variables, approval by tool name
only, no phases, no stop conditions, no first observation before the first model call.

### B. A third graph on the shared loop

Full control over observations, phases and lifecycle, at the cost of rebuilding what lives in
CugaLite's `prepare` and sandbox step: policy matching, tool providers, special-instruction assembly,
skills, knowledge, todos, budgets, timeouts, variables, VERIFY, tracking, the lifecycle hooks, and
function calling, which is CugaLite-internal and which `nodes/AGENTS.md` does not allow another graph
to depend on. The supervisor is the precedent: its adapter, graph and two nodes are 1,131 lines and
it has neither function calling nor tool binding. The SDK, the server and the supervisor are all
wired around the CugaLite subgraph, so each would need a second path. Parity would drift with every
upstream change.

### C. Generalise the existing browser path

The browser path is reachable from the server only, closes its loop outside the graph, spends two
model calls per action, has no policy call site, no special instructions, no human in the loop and
no step limit on the server loop, shares one browser between all conversations and never closes it,
and has no test that drives a browser. There is nothing to generalise except its page-understanding
code, which the new web environment reuses where it stands alone.

### D. A as the backbone, with a thin computer-use layer (recommended in the withdrawn proposal)

The seams S1 to S11. Every guarantee of CugaLite is inherited or adapted at a named point; nothing is
rebuilt. Its weak points: phases inside one loop are less explicit than in a graph of their own, and
the supervisor does not surface a sub-agent's pause today, so a computer-use sub-agent can only run
procedures that need no approval during the run until that is added.

### E. Code blocks against environment helpers

The model writes Python against a few environment functions in CugaLite's default CodeAct mode. It
needs fewer model turns, computes over what it read without a turn per page, and needs no native tool
calling. But tool approval scans the block's text before it runs: it cannot see computed arguments
and cannot stop a block at its third call. A call-time gate could only abort the block, and re-running
the block after approval would repeat the actions before the gated one. What a block may assume about
the page after its first state-changing action is undefined. browser-use moved its product to this
shape; its published comparison is between two code-writing agents and shows a lower cost per task,
not a higher success rate (document 11).

The parts of E that do not touch effects are taken into D:

- read-only composite actions an environment may offer (read every row of a paged list);
- named values, which let a call pass what was read without copying it;
- code for computing over values already read (the `run_python` follow-up of
  `docs/design/fc-through-sandbox.md`).

With the web first, E's advantage on large pages counts for more. `web_extract` answers it: code
reads the part of the page that the task needs, with no model call.

### Scores

Scale: `++` strong, `+` adequate, `-` weak, `--` fails. Criteria 4 and 9 are stated in the general
form that can be judged here: reachability through public extension points, and time to a first
end-to-end run with an environment written outside CUGA.

| Criterion | A | B | C | D | E |
| --- | --- | --- | --- | --- | --- |
| 1. Parity with CugaLite by construction | `++` nothing changes | `--` most of it rebuilt; drifts | `--` none today | `++` inherited or adapted at named seams | `+` inherited, but approval and audit cannot reach an effect inside a block |
| 2. Fit for the loop: observations, phases, lifecycle, stop conditions | `--` none of them | `++` full control | `-` a UI loop outside the graph, no phases, no lifecycle | `+` all of them, at seams | `-` fewer turns, undefined state after an effect, no phases |
| 3. Footprint in shared code when the feature is off | `++` none | `+` separate graph, new wiring in SDK, server, supervisor | `-` changes a path some users run | `+` eleven no-op seams, proved inert by a feature-off snapshot | `++` none |
| 4. Every mechanism a third-party environment needs is reachable through public extension points | `--` no extension points for lifecycle, effects or phases | `+` possible, but every point is new | `--` | `++` interface, classifier, registration, credentials provider, contract suite | `+` the helpers are the interface; governance points missing |
| 5. Fit for the web: large observations, images, tabs, dialogs | `-` observations pile up; text only | `+` | `+` an observation pipeline exists, without governance | `+` compaction and reply-only results; images deferred | `++` code reads only what it needs |
| 6. Robustness across models, including those without native tool calling | `-` function calling only | `+` its own contract | `-` two model calls per action | `+` function calling plus a CodeAct fallback; settled by E1 | `+` no native calls needed; reliability of small models on blocks unmeasured |
| 7. Testable without a model and without an environment | `+` | `+` needs its own harness | `--` no tests, no browser in CI | `++` existing scripted-model pattern, the local HTML test site and its in-memory double, contract suite | `+` |
| 8. Operability: sessions, checkpoints, concurrency, pause and resume | `--` no session owner | `+` | `--` one shared browser, never closed | `+` registry outside state, approval before the effect in a separate node, re-check at commit | `-` a pause cannot stop a running block |
| 9. Time to a first end-to-end run with an environment written outside CUGA | `+` quick and unsafe | `-` longest | `-` | `+` after about four small pull requests | `+` quick |
| 10. Maintenance as upstream moves | `++` | `--` | `--` | `+` small seams covered by snapshot and lifecycle tests | `+` |

## Parity with CugaLite

`I` inherited unchanged; `Ad` adapted, with how; `R` rebuilt, with why; `N/A` not applicable;
`X` not met.

| Capability | A | B | C | D | E |
| --- | --- | --- | --- | --- | --- |
| RP-1 SDK call shapes | I | R: a new graph needs its own wrapper | X: not reachable from the SDK | Ad: one new constructor argument; `InvokeResult` gains optional fields for phase results and the pending action | I |
| RP-2 the five policy types and `policy_decisions` | I; approval by tool name only | R: policy matching lives in CugaLite's prepare | X: no call site | Ad: all five unchanged; approval also consults the effect classification; every decision recorded | Ad: approval sees tool names in the block, not arguments |
| RP-3 special-instruction channels | I | R: assembled in CugaLite's prepare | X: only the final-answer file | I, plus the environment's fragment in its own slot | I |
| RP-4 pause and resume through `FollowUpAction` / `ActionResponse` | I | Ad: the shared approval handler takes an adapter | X: the pause is a hand-off to a driver | I: the `tool_approval` path, with effect fields on the card | Ad: only before a block, never inside one |
| RP-5 step limit, tool-call budgets, timeouts, summarisation, final-synthesis turn | I | R: budgets are seeded in CugaLite's sandbox step | X: no step limit on the server loop | Ad: the step limit is set per run from the procedure (one action costs two steps); phase budgets live in the run record, which prepare cannot reset | I |
| RP-6 tracker, tool-call tracking, run receipt, tracing, hook events | I | R: tracker calls live in CugaLite's adapter and sandbox | Ad: tracker steps only | I, plus progress events | I |
| RP-7 SDK, server, supervisor sub-agent | I; a sub-agent's pause does not surface | R: new paths at all three | N/A: server only | I, with the same sub-agent limit, stated | I |
| RP-8 environment actions and API tools in one run | I | R: providers are CugaLite's | Ad: an API phase, then a browser phase, once | I, plus named values that any argument can reference (S2) | I |
| RP-9 provider-neutral, models without native tool calling | X: function calling refuses to start when nothing binds | R | Ad: structured output per provider | Ad: CodeAct fallback with one literal environment call per block | I |
| RP-10 lazy imports, drivers as extras | Ad | Ad | X: the browser stack is a hard dependency | Ad: package imported lazily; the web driver an extra | Ad |
| RP-11 skills, todos, knowledge, memory, reflection, VERIFY, `find_tools`, spawning, final answer, citations | I | R | X | Ad: defaults for computer-use runs below | I |
| Malformed output: invalid or unknown calls, bad arguments, empty reply, mode violation, provider recovery | I | R: the function-calling machinery is CugaLite-internal | Ad: structured-output retries | I, plus one correction when the model says it is done and the stop condition does not hold | Ad: unextractable code becomes the final answer |
| Lifecycle hooks | I | R: called from CugaLite's adapter and sandbox | X | I | I |
| Checkpointer, durable checkpoints, strict deserialisation | I; observations kept as variables grow every checkpoint | Ad: a new state class in the allow-list | Ad: full page text in state | Ad: one new key; observations stored by reference | I |
| Context summarisation | I; fires often and drops old observations silently | R | X | Ad: compaction at the step boundary keeps the transcript small | I |
| Variables | Ad: every observation becomes a variable | R | N/A | Ad: pages reply-only; what `web_extract` reads, and every API result, kept as named variables that arguments can reference | I |

Defaults of the RP-11 features in a computer-use run (D): reflection is already skipped in function
calling; pre-execute VERIFY off (one more model call per step); memory off (pages and screens can hold
personal data); `find_tools` not needed (an environment offers few tools); skills, todos, knowledge and
sub-agent spawning available but off by default for procedure runs; the final-answer configuration,
output formatters and citations apply to the closing answer. Document 06 gives each its reason.

## What browser-use contributes, and where it does not transfer

browser-use replaced one structured action per step (0.x) with model-written Python cells for a
persistent interpreter (1.0) and removed, on the way, the typed action boundary, the per-action
record, replay, pause and resume, per-step hooks and per-action restrictions. Document 11 reads both
versions from source.

- It transfers: guards in layers that the model cannot reach (the function refuses, the browser
  refuses, a check runs after every step); a reserved last turn for delivery and partial results
  returned on a timeout; a missing success verdict never read as success; a compact listing of the
  page with ids, a mark on what is new and a line saying whether the action changed anything;
  secrets typed by name, never shown to the model; site knowledge written by agents kept out of
  later runs until reviewed; tests that script the model and drive a real worker.
- It does not transfer: code as the action unit for effects, because approval, the audit record and
  "never twice" need a stored, typed call; defaults that reach a vendor's model gateway, a hosted
  browser and telemetry; a guard model that assumes a cooperative model; durability of one process.
- Its evidence is about cost. The release note of 1.0.0 compares two code-writing agents and finds no
  significant difference in success. No public measurement compares code with structured actions on
  the same tasks and models; experiment E1 is that measurement.

## Experiments proposed

None has been run. Each needs a model budget and an approval.

| Id | Question | Design | Measures |
| --- | --- | --- | --- |
| E1 | Which output contract do models follow best: one validated JSON object per step, one native tool call per step, one transaction per step, or one short code block? | Tasks on the local HTML test site and a set of public web tasks, three models (one hosted frontier model, two open models of 7 to 30 billion parameters), five runs per cell, the same prompts apart from the contract | success decided by code, model calls, tokens, latency, malformed outputs and corrections, unsafe-effect attempts |
| E2 | Does a fresh view per phase beat one growing conversation? | With procedures (second milestone): a set of procedures, the recommended contract, both context strategies | success, steps, tokens, failure classes |
| E3 | How much history does the model need? | Latest observation only; latest two; latest plus a running summary | success, tokens per step |

## Risks

1. A misclassified effect. Risk rules are incomplete by nature. An unmatched state is treated as
   unknown and every non-read action on it asks; a deny-list is never the only control; where the
   target allows it, a read-only run uses an identity that cannot write.
2. An effect repeated after a resume or a retry. The approval check runs in `call_model`, before the
   sandbox step that acts; the action records "sent" before it acts and "observed" after; a failure in
   between puts the run in the effect-uncertain state, from which only reads are allowed.
3. Drift of the seams as upstream moves. Each seam has a no-op default, a feature-off snapshot test
   and a lifecycle test at the SDK boundary. The feature-off golden on `main` excludes the prepared
   system prompt (`nodes/cuga_lite/tests/test_feature_off_snapshot.py:113`, `:138`), so the prompt slot
   (S8) needs a golden that pins the rendered prompt before it lands.
4. Models that do not follow the output contract. Experiment E1, and repairs bounded per run.
5. A sub-agent's pause does not surface through the supervisor. Stated as a limit of the first
   version; pause pass-through is its own feature.
6. A page that steers API calls. An instruction planted in a page tries to reach an API through the
   values the model passes on. Every API call keeps its policy and approval check. In a run that has
   read a page, an API tool not marked read-only asks. Named values record their source, and
   document 08 states the rest.

## Decisions to make

1. The name of the agent and of its package.
2. The default approval on the web. The proposal:
   - Reading a page and moving between pages never ask.
   - Submitting a form, buying, sending a message and leaving the allowed sites ask.
   - In a run that has read a page, an API tool not marked read-only asks.
   - A deployment relaxes each rule per site or per tool.
3. Whether screenshots come in the first version or as its first follow-up. The proposal: text
   first, screenshots right after.
4. The replacement of the existing browser path, and the deprecation of `mode = "web"` and
   `"hybrid"` once the new web environment matches them on a test set.
5. Whether experiments E1 to E3 may run, with which models and budget.
6. The CUGA release to target, and the reviewers.
7. Whether a web environment may depend on a third-party browser harness, and who reviews its licence,
   release pace and what it sends out by default.
8. When a tool reaches a procedure's goal with the same effect, authorisation and audit as the user
   interface, whether the procedure must use the tool. The proposed rule: yes, and the interface is
   used only for what no tool covers.
9. Whether the core install should stop requiring the browser-automation and document stacks, a
   packaging change to CUGA of its own.

## Requirements

The design is held to these requirements. Each is stated on its own merits; documents 02 to 10 trace
every one to a mechanism and a test.

### Parity with CugaLite

| Id | Requirement |
| --- | --- |
| RP-1 | Created and invoked through the SDK with the call shapes of `CugaAgent`: constructor style, `invoke`, `stream`, `InvokeResult`, `thread_id` continuity, `user_context`, `variables`, `track_tool_calls`, `config`, callbacks, `checkpointer`, `hooks`, `aclose`. |
| RP-2 | `agent.policies` works unchanged. Each of the five policy types has a defined behaviour in a computer-use run, and `policy_decisions` is populated. |
| RP-3 | Special instructions arrive through every existing channel. |
| RP-4 | Pauses and resumes go through `FollowUpAction` / `ActionResponse`, so an SDK caller, the server UI and a supervisor handle them without a new mechanism. New action ids are acceptable. |
| RP-5 | The existing limits hold: step limit, tool-call budgets per run and per thread, timeouts, context summarisation, the final-synthesis turn when a budget is spent. |
| RP-6 | Runs are visible to the existing observability: tracker steps, tool-call tracking, run receipt, Langfuse, OpenTelemetry, lifecycle hook events. |
| RP-7 | Runs from all three entry points: SDK, server, supervisor sub-agent. |
| RP-8 | Environment actions and API tools combine in one run, and values pass between them in both directions. |
| RP-9 | Goes through `LLMManager` and stays provider-neutral, with a defined behaviour for models and endpoints without native tool calling. |
| RP-10 | Follows the lazy-import rules, has no import-time side effects, and ships drivers and their dependencies as optional extras. |
| RP-11 | Skills, todos, knowledge, memory, reflection, pre-execute VERIFY, `find_tools` and the shortlister, sub-agent spawning, the final-answer configuration and citations each work, are adapted, or are switched off for computer-use runs, with the reason. |

### The environment model

| Id | Requirement |
| --- | --- |
| RE-1 | One interface that every environment implements: lifecycle (open, health, close), observation, action space, settling after an action, risk classification of an action in context, the environment's contribution to the prompt, element identity, capabilities, and a test double. |
| RE-2 | CUGA ships the interface with a web browser first, tested against a small local HTML application that is also the example in every document, and an in-memory double of that application for tests without a browser. A further kind (a shell over SSH, a remote desktop) needs no change in the core. |
| RE-3 | Configuration is split into levels, each with an owner: environment kind (driver code), profile (rules, parsers and risk map for a family of applications), site or instance (address, routes, defaults, masks), procedure, request. |
| RE-4 | Configurable per agent instance and per request. Nothing is read from process-wide environment variables at import. |
| RE-5 | A third party can add an environment kind, a profile, a site, procedures, a risk map and a credentials provider from its own package, without forking CUGA and without CUGA knowing that package's name. |
| RE-6 | Observations are structured objects with one canonical text rendering, bounded in size with a defined strategy when the content is larger, and with element identifiers that are valid action targets for that observation only. |
| RE-7 | Actions are typed and validated against the current observation before execution. An invalid target is an error the model can read and correct, not an exception. Execution is deterministic and every wait is bounded. |
| RE-8 | Deterministic routines of an environment (sign-in, reaching the start state, returning to it, clean-up, sign-out) run outside the model loop. |
| RE-9 | A profile may declare the states it knows by deterministic signatures, each with its element map, its message regions and its risky actions. A matched state gives the observation its identity and feeds stop conditions, risk classification and the binding of an approval. A state that no signature matches is handled conservatively. |

### The loop

| Id | Requirement |
| --- | --- |
| RO-1 | One exchange with the environment per step, with an observation after it. An exchange is one action, or one transaction where the environment declares that it supports one. |
| RO-2 | A defined view of earlier steps. |
| RO-3 | Completion is checked by code wherever a procedure states a stop condition. |
| RO-4 | A stalled run (the same observation after different actions, the same action repeated, an environment that stopped answering) is detected and ended with a clear reason. |
| RO-5 | A malformed model output is repaired or corrected within a bounded number of turns, never raised to the caller as a validation error. |
| RO-6 | Budgets per phase and per run. A failed phase stops the run by default. |
| RO-7 | A run returns structured results (per-phase outcome and answer, extracted values) in addition to text. |

### Procedures

| Id | Requirement |
| --- | --- |
| RS-1 | Procedures are data. Adding or changing one needs no code and no restart. A malformed file is reported and skipped. |
| RS-2 | Parameters have types or patterns, defaults at procedure and site level, and missing required ones are collected from the user. |
| RS-3 | A phase has a goal, an entry condition, a stop condition, a step budget, the classes of effect it may cause and a rule for failure, as data that code enforces. |
| RS-4 | Existing CUGA concepts are used where they fit; every new concept is justified. |
| RS-5 | Whether the agent may act without a matching procedure, and under which restrictions, is a stated decision. |

### Governance and safety

| Id | Requirement |
| --- | --- |
| RG-1 | Approval comes before a session is opened; credentials are resolved only after approval. |
| RG-2 | Approval is decided by code from an explicit user action. A model never decides that the user approved. |
| RG-3 | Every action is assigned a risk class in context (at least read, navigate, write, destructive, leave-environment) by the environment and its site rules, and a policy decides per class: allow, ask or block. |
| RG-4 | Observations are untrusted input. The design states how instructions that appear in a page are prevented from steering the agent. |
| RG-5 | Secrets never enter graph state, checkpoints, logs, traces or prompts. Sensitive regions of an observation can be masked before persistence and before the model. |
| RG-6 | A read-only run is enforceable: by the agent's own gate, and wherever the target allows it by an identity that cannot write. |
| RG-7 | Every run leaves an audit record: who, on whose authority, which target, which procedure and parameters, every action with the identity of the observation before and after, every approval, the outcome. |

### Production

| Id | Requirement |
| --- | --- |
| RX-1 | A session is always closed: on success, failure, cancellation, timeout and process shutdown, with a recovery path after a crash. |
| RX-2 | At most one run per target and identity at a time, also across replicas, with a bounded wait and a clear "busy" answer. |
| RX-3 | Pause and resume are defined for every pause point, including the live session while a human decides, and after a restart. |
| RX-4 | State is serialisable under strict msgpack; no live handles in state. |
| RX-5 | Timeouts at every level: model call, action, step, phase, run. A user cancellation ends the run safely. |
| RX-6 | A write action is never executed twice because of a retry or a resume. Preparing, approving, committing and verifying are separate steps, and a committed action is recorded before anything else happens. |
| RX-7 | Usable by a host LangGraph application, embedded or as a separate service, and behind the CUGA server. The core does not require the browser stack or the document stack. |
| RX-8 | Stated budgets: overhead per step excluding the model, tokens per step, steps per procedure, cost per run, target success rates. |
| RX-9 | A switch that disables the feature completely, and a rollback path. |
| RX-10 | When a failure leaves it unknown whether a state-changing action took effect, the run enters the effect-uncertain state: only reads that establish what happened are allowed, the action is never repeated automatically, and the user is told exactly what is not known. |

### Testability

| Id | Requirement |
| --- | --- |
| RT-1 | Every environment ships a deterministic test double that runs in CI with no network. |
| RT-2 | The loop is testable end to end with a scripted model. |
| RT-3 | One contract test suite runs against every environment implementation, including one written outside CUGA. |
