# The AI, and what it is allowed to do

Homesh can ask a language model things — what a song is like, what a photograph
shows, what you meant by a search. This document is the part that matters before
any of that: who pays, what it may touch, and what it cannot do.

The decisions here were settled in conversation before the code existed. They are
restated as rules because each one is a thing the implementation must not quietly
undo.

---

## The provider is configuration

```
AI_PROVIDER=openrouter
AI_API_KEY=<your key>
AI_MODEL=openai/gpt-oss-20b:free
AI_MONTHLY_CAP_MICROS=0
```

**OpenRouter** first: one key reaches many models, the free tier is genuinely
free, and every answer comes back with what it cost — which is what lets a limit
be arithmetic rather than a hope. **gpt-oss** is the model, on its free tier by
default.

Empty `AI_PROVIDER` means the feature is **absent**, not broken: nothing offers
it and nothing fails.

**The key lives in `.env` and nowhere else.** It is never returned by an
endpoint, never logged, and never written to a table — `/api/ai/status` says
whether a key is present, never what it is. The commit and push guards refuse
anything shaped like one, so it cannot reach the repository by accident.

## Several models, in order

An administrator may give each kind of work (answering, background tagging,
translating a search) an ordered list of models. The first that is free to use
answers; one that is busy, over its limit or gone is skipped for a while and the
next answers. With no list, the model in `AI_MODEL` is used, as before. The list
of what each provider offers is refreshed daily into `ai_models`; it holds
public information and no key.

The lists are set on the **Assistant and AI** page, by an administrator. A model
that stops being offered, or starts to cost money while the cap is zero, stays in
its list and is marked there until somebody removes it; it is never dropped
silently, and the spend gate judges it at every call all the same.

**Gemini** is offered only when `GEMINI_API_KEY` is set *and*
`GEMINI_NO_BILLING=true` -- the owner's statement that the key's Google project
has no billing account. Such a project cannot be charged, which is the rule every
provider here is held to. With the statement missing, Gemini is never called.

## Spending is refused by the platform, not avoided by the code

Software that calls a paid API on a schedule is software that can bill on its own
when it has a bug. So the refusal is arithmetic, and it happens before the call:

- **A paid model is refused outright while the cap is zero**, which it is until
  somebody sets it. There is no path on a fresh install that spends anything.
- Above zero, the month's spend is **summed from `ai_calls` and checked before
  each call**. A budget alert reports after the fact; this refuses beforehand.
- **Spending is granted per account** (`users.may_spend_on_ai`; the owner always
  has it). Everyone else in the household can use the free model and cannot run
  up a bill.
- Costs are stored in **millionths** of a unit of currency. A request to a free
  model is 0 and a paid one is a fraction of a cent; neither is representable in
  whole cents, and floating point has no business counting money.

## Every attempt is on the record

`ai_calls` holds one row per attempt — **including every refusal**, which is the
interesting entry, since a refusal says the cap held or that somebody asked for
something they may not have. Each row is who asked, what for, which model, how
many tokens, how much it cost and how long it took.

**Never the question and never the answer.** It is an account of the work, not a
copy of the content. `/api/ai/history` reads it back, administrators only,
because it names who asked for what across the whole household.

## Your questions, and what was changed

Agreed in October 2026 (`AI_PLAN.md`, section 6), and separate from the record
above. The server keeps both; nothing asks questions yet and no screen shows
them.

- **Your history** (`ai_questions`): what you asked and what came of it. Only
  you read it, not even an administrator, and you can search it and clear it,
  one entry or all. Removing an account removes its questions.
- **The audit** (`ai_actions`): what the assistant changed, was refused, or is
  waiting to be allowed to do. Administrators search it and export it, up to 92
  days at a time. It outlives both the question and the account, and it never
  contains the wording of a question.

Search forgives a typo only in ASCII letters, because the database's locale is
C; other scripts are found by the words as written. Both are in the database, so
both are in its backups. The assistant is not offered on the standby.

## The AI holds no privileges of its own

It calls the same authenticated API the interface calls, as the person who asked,
so scope is enforced by the code that already enforces it rather than by the
model behaving well. Concretely, it **cannot**:

- add or remove rooms;
- change anybody's permissions;
- act beyond the asking person's own access;
- delete anything without a confirmation;
- send anything out of the house without somebody pressing something.

`server/app/ai.py` reaches neither the catalog nor the API: a caller hands it
text and gets text back. Whatever acts on the answer does so as the user.

## Letting Claude read a folder

Claude Code or Claude Desktop on the PC can list, search and open the files of
one folder you choose, and can never change, move or delete anything. It signs in
with a **read-only key** belonging to an ordinary account, not as you: an AI
driving your own signed-in browser would act with all your rights, every folder
and every administrator's control.

**Whatever Claude opens is sent to Anthropic**, the company behind it: a
document's text, a photo scaled down to 1568 pixels, a video's still picture, a
song's tags. Choose the folder with that in mind.

1. **Make an account for it** in People, and give it only the folder to be read,
   as you would for a person. It must stay an ordinary account: a key is refused
   for an administrator or the owner, and stops working if its account is made
   one later.
2. **Make the key** on the PC, with Homesh running:

   ```powershell
   .\tools\reader-key.ps1 -Account <the account's handle>
   ```

   The key goes to `.local\reader-key`, which is not tracked, and is not printed.
3. **Install what the tool server needs**, once:

   ```powershell
   python -m pip install --require-hashes -r tools\mcp\requirements.txt
   ```
4. **Add it to Claude.** For Claude Code, from the repository:

   ```powershell
   claude mcp add homesh -- python tools\mcp\homesh_mcp.py
   ```

   For Claude Desktop, add a server to its `claude_desktop_config.json` whose
   `command` is `python` and whose `args` is the full path of
   `tools\mcp\homesh_mcp.py`.

It offers three tools, all marked read-only: `list_folder`, `search` (by name),
and `get_file`, which gives a photo as a picture, a document's text, a video's
picture and length, and a song's tags and length. A long document comes about
100,000 characters of pages at a time, ending with the `from_page` to ask for
next. A scanned document has no text, so its pages come as pictures instead,
four at a time, which Claude reads as it reads a photo. A PDF may be up to
256 MB; the last one opened is kept in memory, so paging through it does not
fetch it again. File names and paths are shown as the library shows them.
It talks only to Homesh on this PC (`http://localhost:8080`; `HOMESH_URL` to
change it, which must stay on this machine), and nothing is opened to the
network.

What keeps it to reading is the server, not the tool: a key works only for `GET`
on a short list of reads (`ALLOWED` in `server/app/apikeys.py`), and is refused
anywhere else before the route runs, so a route added later is closed to keys
until someone adds it on purpose. Each file it opens is written to the audit log
as `apikey.read`, with the file and the key.

`.\tools\reader-key.ps1 -List` shows the keys and when each was last used;
`-Revoke <id>` stops one working. Making a new key does not stop the old one.

## What is cached, and why that makes it cheap

Judgements land in `item_metadata` with `origin='ai'`, beside the file's own tags
and never overwriting them. Embeddings and earlier answers are cached the same
way. Later questions filter locally first and only ask about what is not known
yet — which also means it keeps working offline once warm.

## Spoken commands stay in the house

The words are turned into text **here**, by whisper.cpp on the PC, and never sent
to a provider. That is a deliberate split: what you *said* is the most private
thing in the whole feature, and the model that acts on it only ever needs the
text.

It is also the one speech job this machine can do. Transcribing a video library
on a low-power CPU is far too slow to be worth starting; a five-second
"play something mellow in the kitchen" is a fraction of a second. So speech is
on demand, never bulk.

## What is built

- ✅ The provider layer, the caps, the permission, and the record
  (`server/app/ai.py`, migration 026).
- ✅ `/api/ai/status` — whether it is on, which model, and for an administrator
  what has been spent this month.
- ✅ `/api/ai/history` — what it has been asked to do.
- ✅ The **Assistant and AI** page (`web/src/Ai.tsx`): providers, the model list
  for each task, the night hours, and the record of requests.
- ✅ The server side of each person's history and the household's audit
  (`/api/assistant/history`, `/api/assistant/audit`; `server/app/aihistory.py`,
  migration 030).
- ✅ Read-only keys and the MCP server that lets Claude on the PC read one folder
  (`server/app/apikeys.py`, migration 031, `tools/mcp/homesh_mcp.py`).
- ⬜ Everything else is planned in **`AI_PLAN.md`** — embeddings, video, faces,
  the model catalogue, the background worker, history, voice and tagging, with
  the order to build them in.
- ⬜ Whisper on the PC for spoken commands, and the tagging pass over the
  library; then the questions that use them: commands, finding things, content
  search. Each one calls the layer above rather than a provider.
