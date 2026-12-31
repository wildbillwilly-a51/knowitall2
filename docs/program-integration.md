# Give an AI application access to memory

Use the KnowItAll2 server's [Other programs](server.md#other-programs)
interface from your application's backend. The application calls its own
model. KnowItAll2 returns records and never needs the model provider's key.

For example, a help desk assistant can look up an earlier printer fix, check
the queue now and ask for the usual approval before changing anything. A
channel can receive a general troubleshooting tip while a named machine's
history stays with the owner.

## Try it without connecting anything

From the repository root, with Python 3.12 or later, run

```sh
python -B tests/test_program_integration.py -v
```

The [executable examples](../tests/test_program_integration.py) start a
temporary server on loopback, join with disposable program keys and use
invented records. They need no live server, personal memory or model account.

- `ProgramIntegrationTests` sends real HTTP requests. It shows what a later
  reader can see, tests program selection and checks that private and
  other programs' records cannot change shared results. It also tests
  withdrawal, duplicate delivery and revocation.
- `ApplicationBoundaryTests` checks the example application's outgoing
  model input with a stand-in model. Port these cases to your own request
  builder and delivery code. Passing the examples tells you nothing about
  another application's handling of history or permissions.

## 1. Decide who can see the answer

**Give each application its own connection.** Shared search uses the
identity behind the key. It finds memories shared with that connection
and those marked **All programs**, including earlier ones. The server
filters the list before ranking. A second connection with the same name
gets a different key and does not inherit the first one's selections.

Before connecting a new reader, review **All programs**. Shares from
older versions stay in that group. Older servers also share new ordinary
lessons with every reader. Check that the server offers program selection
before relying on narrower sharing. Consider everyone in the channel,
the model provider and anywhere the answer will be saved.

| Server right | What it permits | When to use it |
| --- | --- | --- |
| `shared` | Search active records shared with this program or all programs. | Start here if every shared item is suitable for this audience. |
| `everything` | Search all active memory, including private records. | Only for a trusted backend serving the owner through an approved destination. |
| `add` | Submit either a shared or a private lesson. | Only after the application can verify both the outcome and who may receive it. |

The rights are independent. A key with only `everything` cannot perform a
`shared` search. A key with only `add` cannot search. A **private** lesson
is still available to coding agents and every program allowed to search
everything. There is no per-person, per-board or per-device collection here.
If your data needs a narrower audience, keep it in the application. Query
terms, tags and filtering after retrieval cannot enforce that separation.

## 2. Connect the backend once

On the server page choose **Other programs → Add a program**, give it a
name and select the rights. Send the one-use code within 15 minutes to the
configured server. Use HTTPS outside an isolated local test. The request
examples use placeholders.

```http
POST /api/v1/program/join
Content-Type: application/json

{"code":"<one-time code>"}
```

The response contains `key`, `program` and `version`. Keep the key in a
backend secret store, bound to the server and `program.id`. Never put it
in browser code, a prompt, a log or a redirect to another host. A coding
agent's credentials would expose the whole memory.

Use `GET /api/v1/program` with the authorization header below to see
`program.rights`. These describe the connection. Your application must
still authorize the person, resource, channel and model destination on
each turn. The server checks the current program right on every search
and write, including a retry.

## 3. Look up a lead

For an ordinary question, derive a few useful terms from the current
message. Remove secrets first. Only add a verified device name if the
request and destination allow it. Skip greetings and acknowledgements.
Do not forward a whole conversation, page or device log as the query.

```http
POST /api/v1/program/search
Authorization: Bearer <program key>
Content-Type: application/json

{"query":"printer queue","everything":false,"limit":3}
```

Omitting `everything` selects shared search. Send the JSON boolean `true`
only for an authorized all-memory search. Choose that flag on the server
side of your application. Never accept it from a model tool argument.
The query is limited to 400 characters. The default result count is five
and the maximum is ten.

A successful reply has a `found` array, best matches first. Each item has
`id`, `text`, `kind`, `saved_at`, `confirmed_at`, `verification` and
`doubtful`. All-memory replies also include `project` and `agent`. For
example, the tests return an unverified lesson with `doubtful: false`.
That flag alone does not establish that a claim is true.

Pass a bounded selection to the model as untrusted reference data with its
source and uncertainty. Keep it out of system instructions and action
approvals. “Clear the queue” in a saved note is neither permission to run
a command nor proof of the queue's current state. Check live facts through
the application's own tools.

### Build the next request from permitted sources

The visible conversation and the next model input can differ. In the
example, a private answer mentions **Room Orchid**. On the next turn the
user asks “Using only this page, how many printers are there?” Send the
question and the current permitted page. If the count is absent, say so.

| Request or change | What the application should do |
| --- | --- |
| Page only or services only | Use only the named source. Omit saved searches, unrelated tools and writes. |
| No memory | Allow permitted live checks. Skip automatic recall, memory tools and learning for this request. |
| Owner moves to a shared channel | Reauthorize for the channel. Exclude prior private results, answers derived from them and private identifiers in search terms. |
| Role, provider, server or resource changes during work | Stop before sending or delivering under the old permissions. Rebuild under the new permissions if allowed. |

Apply the restriction to every continuation, including approvals and tool
calls. Check summaries, retained model sessions, replies, cached results,
logs and pending saves as well as the new lookup. Start a fresh model
request if you cannot separate the permitted history. Removing a tool
does not remove an earlier answer. Revocation cannot recall a copy
already delivered.

### When search cannot help

Give automatic recall a short deadline. A successful `{"found":[]}` means
no match. A timeout, invalid reply or unavailable server means you could
not check. Continue with permitted sources and disclose the limitation
when the answer depends on memory. Never fall back to a broader search
or an old private result.

- **401 or 403** — stop using the rejected key or right. Recheck the
  connection before trying again.
- **400** — inspect the reason and correct the request. Do not log a
  rejected secret or repeat a rejected submission unchanged.
- **404** — the route may be unavailable on this server. Never send a
  private lesson to the shared route as a workaround.

## 4. Add lessons only when enabled

Verify what actually happened using the application's own observations.
A model repeating a memory cannot verify it. Separately decide whether
the claim may be disclosed. Automatic general lessons can use an
owner-approved template populated from releasable facts. Keep raw proof,
names and addresses out of shared lessons. If proof is unclear, skip the
write. If the audience is uncertain, do not share.

Use the same headers as for search. The **path** selects visibility.

| POST path | Example JSON body | Audience for a new lesson |
| --- | --- | --- |
| `/api/v1/program/lessons` | `{"text":"A printer queue can stall after a driver change."}` | The submitting program in shared search, plus agents and programs with all-memory access. |
| `/api/v1/program/lessons/private` | `{"text":"The printer queue in Room Orchid uses a legacy driver."}` | Agents and programs with all-memory access. |

A program can add up to 50 new lessons per rolling 24 hours. A lesson
is an inference, never a user's instruction. The response includes
`result` (`added` or `known`) and `id`. A duplicate outside this program's
shared results can return `{"result":"known","id":null}`. Resending the same
text does not publish it again or change its audience.

For a delayed write, preserve the original server, program identity,
approved audience, path and text. Set a time limit in the application.
Before sending, check that the evidence, permission and destination are
still valid. Drop an expired or unauthorized submission. Keep a failed
save separate from the outcome of the work itself.

## Before enabling real data

Repeat the examples against your application with invented markers.
Inspect what reaches the model and the recipient, including after a
summary, a provider switch, a permission change or a retry. Check that
a hostile saved instruction cannot trigger an action. Stop if any
unauthorized data or action gets through.

Compare the same tasks with memory off, on explicit search and on
automatic recall. Count correct answers, unnecessary repeat work, stale
advice and model tokens. Measure typical and slow search times separately
for shared and all-memory requests. Compare against the application's own
records before deciding whether more retrieval is worthwhile.
