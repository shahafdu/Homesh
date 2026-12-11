# 09 - Letting an AI on the PC read one folder

Read [`README.md`](README.md) first. Needs nothing from the AI tracks.

| Task | Section |
|---|---|
| R1 Read-only keys and an MCP server for Claude on the PC | 1 |

## 1. R1

### 1.1 What the owner asked for

Claude (Claude Code or Claude Desktop, running on the PC) may list, search and
look at the files of one chosen folder, and can never change, move or delete
anything. The server already guarantees the second half: every granted folder
is a read-only mount and no endpoint writes to the library. What is missing is
a way for a program, rather than a person with a passkey, to sign in, limited
to reading, and a tool server Claude can call.

The alternative, an AI driving a signed-in browser, acts with the owner's full
rights: every folder, and the administrator's controls. That is what this
avoids.

### 1.2 The reader account

An ordinary account, made in People and given only that folder through the
existing access rules. Nothing new: the access code already confines what
`/browse`, `/search`, `/items/*`, `/thumb`, `/stream` and `/api/documents`
return to what an account may see.

### 1.3 Keys (migration `api_keys`)

```sql
CREATE TABLE IF NOT EXISTS api_keys (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name        text NOT NULL,
  key_hash    bytea NOT NULL UNIQUE,      -- sha256, like sessions
  created_by  uuid REFERENCES users(id) ON DELETE SET NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  last_used_at timestamptz,
  revoked_at  timestamptz
);
```

- A key is `hk_` plus `secrets.token_urlsafe(32)`, shown once and never stored.
- **Refused for an administrator or the owner**, when made and again on every
  use (a key whose account later became an administrator stops working). A key
  must never carry more than reading.
- Made and revoked from the PC only, inside the api container:
  `python -m app.apikeys create --account <handle> --name <label>`,
  `... list`, `... revoke <id>`. No web page, no route: whoever can run that
  already controls the server. `tools/reader-key.ps1` wraps it and writes the
  new key to `.local/reader-key` (untracked), never to the console twice.

### 1.4 Using a key

- `Authorization: Bearer hk_...` is read by `optional_user` when there is no
  session cookie.
- **A key works only for GET, and only on an allowlist**: `/api/browse`,
  `/api/search`, `/api/sources`, `/api/items/{id}/url`, `/api/thumb/{id}`,
  `/api/stream/{id}`, `/api/documents/{id}/pdf`, `/api/health`. Anything else
  with a key, any method, is 403 before the route runs, in one middleware, so
  a new route is closed to keys until it is added deliberately. A test walks
  every route (as `test_readonly.py` does) and asserts that.
- Throttled with `hit("apikey", key_id, Limit(600, 10 minutes))`; wrong keys
  count against the sign-in bucket.
- `last_used_at` updated at most once a minute. Each opened file (`/stream`,
  `/thumb`, `/documents`) is written to `audit_log` as `apikey.read` with the
  item id and key id, so what Claude looked at can be seen afterwards.

### 1.5 The MCP server (`tools/mcp/homesh_mcp.py`)

A stdio MCP server using the official `mcp` Python SDK, pinned with hashes in
`tools/mcp/requirements.txt`. It runs on the PC, started by Claude, and talks
only to `http://localhost:<port>` (from `.env`'s published port, default
8080) with the key from `.local/reader-key`. Nothing is opened to the network.

Tools, all read-only and marked so (`readOnlyHint`):

- `list_folder(path="")` -> folders and files with name, kind, size, date, id.
- `search(query, under="")` -> the same rows.
- `get_file(id)`:
  - photo: the image, scaled to at most 1568 px on the long side, as image content;
  - document: its text (PDF from the server, text by `pypdf`), capped at
    100,000 characters with a note when cut;
  - plain text: the text, same cap;
  - video: the server's thumbnail plus duration and size;
  - audio: tags and duration only.
- Responses carry the file name and path as the library shows them.

Errors come back as plain sentences ("That file is on a drive that is off").

Setup in `docs/AI.md` ("Letting Claude read a folder"): make the account,
give it the folder, run `tools\reader-key.ps1`, then
`claude mcp add homesh -- python tools\mcp\homesh_mcp.py` or the Claude
Desktop equivalent. Says plainly that opened files are sent to the AI provider.

### 1.6 Tests

Server (`test_apikeys.py`):
- a key reads the reader's folder and sees nothing outside it;
- every non-allowlisted route, and every non-GET method, refuses a key (walk);
- a key for an administrator is refused at creation; an account promoted later
  stops working;
- revoked and unknown keys get 401; the throttle applies;
- reads are audited; the key is never logged (query strings already are not).

MCP (`tools/mcp/test_homesh_mcp.py`, run in CI with a fake server):
- each tool's output shape; image scaling; the text cap; a refused request
  becomes a sentence.

### 1.7 Afterwards

Rebuild the PC. Make the reader account and give it the folder, run
`tools\reader-key.ps1`, and add the MCP server to Claude.
