# AGENTS.md

Engineering notes for AI agents maintaining, refactoring or debugging **dsh-bili-duty**.

This repo is a **thin operational layer** around two upstream DSH plugins. It does not
re-implement "browse Bilibili". It adds the three things upstream lacks: a **gated exit**,
a **feedback loop**, and a **manual control surface**.

Read §0 and §8 before touching anything. Most of the file formats here are *contracts*
consumed by the upstream plugin; changing a format silently breaks it.

---

## 0. Non-negotiables

1. **Do not fork the upstream plugins.** Two files are patched
   (`vendor/bilibili-mcp/mcp_server.py`, `index.js`). Everything else must live in
   `bili-profile/` or `patches/`.
2. **Safety lives in code, not in prompts.** Advice in `duty.md` is a soft constraint.
   Anything that must never happen needs a gate in `mcp_server.py` (§5).
3. **The duty profile is deliberately minimal-privilege** — no filesystem, no shell,
   no network for the model inside a duty round. Never "fix" a missing capability by
   widening that profile; add a narrow tool instead.
4. **`seen.md` and `out/<date>.md` are upstream-owned contracts.** The host counts
   `### BV…` lines in the daily report to compute quota. Never change those formats.
5. **A duty round must be async.** One round takes 2–5 min; the console scans DMs every
   15–60 s. Never make the console block on a round.
6. **Never send a comment to anyone but the account owner.** Dedup and authorship checks
   are in §5.6.
7. **All writes are idempotent or guarded.** Every scheduled script may run twice
   (scheduled task + tray poller race for the same lock).
8. **Windows specifics are load-bearing** — see §12. Line endings, PEP/console subsystem,
   and PowerShell quoting have each broken this project more than once.
9. **Never commit** credentials, `local.json`, `persona.md`, `画像*.md`, `duty.md`,
   `*.vbs` with absolute paths, session exports, or anything under `_dev/`.
10. **Run the tests before and after any change** (§11). They are offline and take ~15 s.
11. **Never pop a console window — under any circumstance** (owner's hard rule, 2026-12-17).
    Every `subprocess.run/Popen` / `asyncio.create_subprocess_*` in a resident script must pass
    `creationflags=CREATE_NO_WINDOW` (or `DETACHED_PROCESS | CREATE_NO_WINDOW`).
    `os.system` / `os.popen` are banned outright — there is no way to hide them.
    Every launcher `.vbs` needs `On Error Resume Next` (wscript raises a **modal dialog** on
    error) and `sh.Run …, 0, …` (window style 0 = hidden).
    The one exemption is the tray's explicit "打开命令行窗口" button — a console *is* the point
    there, and the owner clicked it. `bili-profile/测无窗口.py` enforces all of this statically.

---

## 1. System map

```
┌─────────────── duty round (upstream plugin spawns it) ───────────────┐
│ dsh --profile bili-duty --patch ~/.dsh/bili-duty/headless-overlay.yml │
│ cwd = ~/.dsh/bili-duty                                                │
│ tools = B站 read-only + 3 narrow write tools + gates in mcp_server.py │
└───────────────────────────────┬──────────────────────────────────────┘
                                │ DMs: "1=10 3=11 5=-1 4 color is nice"
┌───────────────────────────────▼──────────────────────────────────────┐
│ 私信控制台.py  (DM console, runs every 15s from tray / 60s from task) │
│  1 lock → 2 fetch → 3 heartbeat → 4 reconcile → 5 render prefs        │
│  6 ingest+receipt → 7 ask follow-up → 8 dispatch each message         │
│  Dispatch priority: keyword cmds > ask answers > /commands > ratings >│
│                     chat                                              │
│  Also OWNS scheduled delivery (11:30 / 21:30) — see §4.2              │
└───────────────────────────────┬──────────────────────────────────────┘
                                │ keywords + prefs + verdict tags
┌───────────────────────────────▼──────────────────────────────────────┐
│ config.json:keywords → next round's search direction                  │
│ duty.md PREFS block  → next round's rules (re-read every round)        │
└──────────────────────────────────────────────────────────────────────┘

托盘控制台.py (tray, resident): polls the console every 15s, shows state,
starts/stops the DSH host, and heals the deployment (§6).
```

Two independent clocks matter:

- **DM ingestion**: every 15 s — driven by the resident daemon
  (`私信控制台.py --daemon`), with the tray poller and the 60 s task as fallbacks (§4.1).
- **Content delivery**: 11:30 and 21:30 Beijing time (§4.2).

---

## 2. Runtime layout — `~/.dsh/bili-duty/`

Everything stateful lives here. `DUTY` is resolved as
`$BILI_DUTY_HOME` > `local.json:dutyHome` > `~/.dsh/bili-duty`.

| File | Writer | Reader | Contract |
|---|---|---|---|
`config.json` | upstream settings UI / our scripts | both | **single source of truth** for `keywords`, `perDay`, `dmMode`, `dmUid`, `excludeWords`, window switches |
`duty.md` | owner (hand-edited) / `偏好.mjs` | duty round **every round** | charter incl. auto-generated `<!-- PREFS:BEGIN…END -->` block |
`persona.md` | owner | duty round / chat rounds | speaking style |
`seen.md` | duty round (`duty_seen_append`) | us | two logical tables in one file, distinguished by the **last** column: `挑了`/`跳过`/`评论` |
`out/<YYYY-MM-DD>.md` | duty round / `对账补记.mjs` | host (quota) | host counts `^#{2,3}\s*BV…` lines |
`ratings.jsonl` | `评分.mjs` | us | one JSON per line; `score:null` ⇒ text-only review (the "buffer") |
`scoring-state.json` | `评分.mjs` | `评分.mjs` | processed DM ids (idempotency) |
`待追问.json` | `评分.mjs` | console | at most **one** pending follow-up, 24 h TTL |
`判据统计.json` | console | `偏好.mjs` | verdict-tag counters |
`降权.json` | `评分.mjs` | `偏好.mjs` | first `-1` demotes softly; second deletes |
`prefs.json` | console / tray | both | gate params: `maxDurationMin`, `minPlay`, `banUps` |
`console-state.json` | console / tray | both | `lastTs`, `handled[]`, heartbeat (`lastScan`,`scans`), `failStreak`, `autoSent`, `lastGiveAt` |
`console.log` | both | human | the only trace when running headless |
`headless-overlay.yml` | upstream plugin / `ensure_overlay_tools()` | duty round | `--patch` layer: service switches + **`BILI_MCP_TOOLS` whitelist** |
`mcp_server.py` | `应用补丁.py` / `ensure_mcp_patched()` | duty round | must be byte-identical to `patches/mcp_server/patched.py` |
`sent-bvids.txt` | `mcp_server` on successful DM | `mcp_server` | **only reliable "already delivered" source** |
`delivered.jsonl` | `mcp_server` on successful DM | `评分.mjs` | **delivery ledger, BV is the primary key** — where `3=10` resolves to a real video (§3.5) |
`replied-comments.txt` | `mcp_server` on successful comment | `mcp_server` | per-video comment dedup |
`meta-cache.json` | `mcp_server` (`_meta_cache_put`) | `mcp_server` | BV → metadata, 6 h TTL, ≤ 400 entries; saves repeat `view` calls (§5.9) |
`run-lock.json` | upstream plugin | console | `{pid,ts}`; **judge by pid, not mtime** |
`console.lock` | console | both | polling mutex, 300 s TTL — **only** covers fetch + decide (§4.1) |
`work.lock` | console | both | slow-work mutex, 1800 s TTL — reconcile/prefs/scoring/chat (§4.1) |
`round-spawn.lock` | console | both | spawn mutex, 120 s TTL — closes the gap before `run-lock.json` appears (§4.2) |
`tray.pid` | tray | tray | single-instance marker (bare pid string, **not** JSON) |
`console-daemon.pid` | console `--daemon` | console / tray | same idea for the scan daemon (§4.1) |

---

## 3. Data contracts (exact formats)

### 3.1 `seen.md` rows

```
| 2026-11-18 | BV1iLxw6cEPV | <title> | <up> | 挑了 |
| 2026-11-18 | BV1iLxw6cEPV | <title>｜评论 rpid=324371032448 root=… | <up> | 评论 |
```

Parsing rule (used by `对账补记.mjs` and `patched.py`):

```python
cells = [c.strip() for c in line.split("|")][1:-1]   # leading '|' ⇒ cells[0] is '' after split
# cells == [date, bvid, title, up, status]
```

- `cells[1]` is the BV, `cells[-1]` is the status.
- **`跳过` ≠ delivered.** Only `挑了` and `评论` mean "the owner has seen this".
- There is **no separate comment table.** Comments are rows with status `评论`.

### 3.2 `ratings.jsonl`

```json
{"at":"2026-11-18T03:12:00.000Z","date":"2026-11-18","bvid":"BV1…","title":"…",
 "score":11,"note":"有深度","src":"dm","msgKey":"…"}
{"at":"…","date":"…","bvid":"BV1…","title":"…","score":null,"note":"调色真舒服",
 "polarity":"positive","learned":false}
```

- `score:null` ⇒ text-only review (buffer). `learned` flips when consumed by `learnBuffer()`.
- Duplicate protection: `msgKey` (in `scoring-state.json:processed`) **and**
  `bvid|date|score` triple check.

### 3.3 Message keys the console hands to `评分.mjs`

`BILI_SKIP_MSG_KEYS` — comma-separated DM keys that were consumed as *follow-up answers*,
not reviews. Without it, `3 4` gets recorded as a text review with `note:"4"`.

### 3.4 `mcp_server.py` stdout protocol

After ingesting, `评分.mjs` prints one machine-readable line:

```
__FEEDBACK__ {"rows":2,"scores":[…],"texts":[…],"asks":1,"added":["x"],"removed":[]}
```

The console parses it into a human receipt. If you change the payload, change
`parse_feedback()` too.

### 3.5 `delivered.jsonl` — the delivery ledger (BV is the primary key)

```json
{"bv":"BV1…","n":3,"seq":7,"date":"2026-12-01","at":"2026-12-01T03:30:00Z","title":"…"}
```

- **`bv` is the primary key**: one video, one row, ever. Re-delivering the same BV appends nothing.
  (Owner's call, 2026-12-01: *"ID 就用视频号"* — no parallel numbering scheme.)
- `n` = its `[N]` in that particular message; `seq` = which message of the day (1-based).
  Together they let `评分.mjs` turn `3=10` into a real BV.
- `date` is Beijing time (matches `seen.md`); `at` is UTC ISO (matches `ratings.jsonl`) for ordering.
- Written by `_delivery_ledger_append()` inside `_record_sent()`, i.e. **only after a send
  actually succeeded** — the same moment `sent-bvids.txt` is appended.
- Broken lines are skipped rather than fatal; `自检.py` reports bad lines and duplicate BVs.

**Why it exists.** Attribution used to be reverse-engineered from DM text
(`buildBatches()` scraping `[N] … BV` out of sent messages). That history is paginated
(20–50 messages), so batches silently went missing — and `batchForMsg()` ended with
`return pick || batches[batches.length - 1]`, falling back to **the newest batch**. A reply
that predated every delivery therefore got attributed to the latest one. Now attribution is
a lookup, and `batchForMsg()` returns `null` when nothing precedes the reply.

`buildBatches()` still falls back to the old scraping (`legacyBatches()`) **only when the
ledger is empty** — so a machine that has not been upgraded yet keeps its history.

---

## 4. Flows

### 4.1 One DM scan (console)

```
── 快段（holding console.lock, TTL 300s）─────────────────────────────
1. acquire_lock()                      # O_EXCL; skip if another run holds it
2. fetch_msgs(20)                      # success ⇒ heartbeat (lastScan, scans+1)
3. maybe_auto_send()                   # see §4.2 — fires before the early return
4. if no incoming messages at all ⇒ return
5. fresh = messages newer than lastTs and not in handled[]
6. if not fresh ⇒ return

── 慢活（holding work.lock, TTL 1800s）───────────────────────────────
7. acquire_work_lock(); if busy ⇒ return (messages stay unclaimed, next tick retries)
8. re-read handled[] and re-filter fresh     # another process may have claimed them
9. CLAIM: write lastTs + handled[] **before** doing any work
10. release_lock()                           # polling lock ends here — inbox keeps scanning
11. run 对账补记.mjs                          # pure file read, idempotent
12. run 偏好.mjs                              # renders PREFS block into duty.md
13. run 评分.mjs with BILI_SKIP_MSG_KEYS, send receipt
14. if a pending ask exists and not asked ⇒ send it, mark asked
15. dispatch each fresh message, in this exact priority order:
     ① keyword command  (/kw, "加词：X" style)
     ② answer to the pending ask (bare digits only count once it was sent)
     ③ /command
     ④ rating / text-only review  ⇒ record silently, do NOT reply
     ⑤ anything else ⇒ one-shot chat round (yields if a duty round is running)
16. release_work_lock()   (main() also releases it in a finally, as a safety net)
```

**Why two locks** (2026-12-01 audit, P1): the old single 300 s lock wrapped reconcile (180 s),
prefs (120 s), scoring (180 s) and chat (300 s) — worst case far beyond its own TTL, so the
next tick could grab the lock and re-process the same messages (duplicate replies), and the
inbox could not be scanned at all while a chat round ran. The lock now only covers
fetch + decide; the slow half has its own longer lock, and the claim happens **before** any
slow work so a crash mid-way cannot cause double handling.

**Ordering is semantic, not cosmetic.** A rating must never be swallowed as a chat line,
and a keyword command must never be swallowed as a text review.

**Who actually runs the scan** (2026-12-17). Three callers exist and they used to all scan:

| Caller | Cadence | Note |
|---|---|---|
`私信控制台.py --daemon` | every `CONSOLE_DAEMON_SEC` = 15 s | **resident background process**, independent of the tray. Writes `console-daemon.pid`. Single instance. |
tray `Poller.scan_once()` | 15 s, in-process | **skips** when `daemon_alive()` — it is the fallback |
`DSH-BiliScoring` task → `console-launch.vbs` | every 60 s, fresh process | **skips** when `daemon_alive()` — it degrades to a watchdog |

The daemon loop is `acquire_lock → asyncio.run(run()) → release_lock`, then sleep. A failed
round is logged and retried on the next beat — it must never take the daemon down. When the
daemon dies, both other callers immediately resume their old behaviour, so there is no gap.

Before this, scanning was only as continuous as the tray was alive: close the tray and the
cadence fell back to one fresh process per minute (each paying the import + lock cost).

### 4.2 Scheduled delivery (console owns it)

The upstream plugin's windows (`noon 12:00–14:00`, `night 18:00–09:00`) are **disabled**
in `config.json` (`noon:false, night:false`) because:

- `inWindow()` returns `true` for *any* time on weekends ⇒ the first tick at 00:00 consumes
  **both** window markers for the whole day ⇒ nothing runs during the day.
- 18:00 delivery is 4–5 h before the owner actually watches (empirically 12–13 h and 22–23 h).

Instead `maybe_auto_send()` runs inside the DM scan loop (before step 4 above):

```
AUTO_SEND_TIMES = ["11:30","21:30"]   AUTO_SEND_PER = 10   AUTO_SEND_MSGS = 4
AUTO_SEND_GRACE_MIN = 90              AUTO_SEND_MAX_TRIES = 3   AUTO_SEND_RETRY_MIN = 10
```

**A slot counts as delivered only when a delivery receipt exists** (2026-12-01 audit, P1-①).
Previously the slot was marked sent the instant `spawn_round()` returned a pid — which proves
the *process started*, not that anything arrived. A round that died to `AUTH: 403`, a broken
plugin tree or a network drop left the owner with no DM at all, **silently**, and the next
tick at 21:30 still believed the noon batch had gone out.

```
receipts = delivered.jsonl rows whose `at` falls in [slot, slot + 90 min) today
```

- `len(receipts) >= AUTO_SEND_PER` ⇒ mark `autoSent[date].push(slot)`, done.
- `0 < len(receipts) < AUTO_SEND_PER` ⇒ **top up** with another round. Dedup gates (§5.3) make
  re-sending safe; `build_give_prompt(n, already=k)` tells the round "k already delivered, send
  the remaining n-k" and numbering restarts from `[1]`.
- `len(receipts) == 0` ⇒ retry, at most `AUTO_SEND_MAX_TRIES` attempts, spaced by
  `AUTO_SEND_RETRY_MIN`. After that: log the give-up **once** and stop; the slot is *not*
  marked delivered, so `/status` still shows the truth.
- Retry accounting lives in `console-state.json:autoTries[date][slot] = {n, lastAt, pid, gaveUp}`
  and is timed with `now_bj().timestamp()` — **not** `time.time()` (two clocks in one function
  cannot be tested and drift apart).

`spawn_round()` also takes `round-spawn.lock` (120 s) so a manual `/give` and the scheduler
cannot both start a round during the window before the plugin writes `run-lock.json`.

**Giving up is loud** (added 2026-12-16). `maybe_auto_send()` queues a message in
`console-state.json:alerts[]`; the scan loop drains it and **sends a DM**. Deliberately not a
log line: the DM path is plain Bilibili HTTP and keeps working when the model route is dead —
which is exactly the situation that went unnoticed for 11 days. At most 20 alerts are kept, and
the queue is only cleared after a successful send.

- `build_give_prompt()` inlines the whole charter (the round has no filesystem) and
  emits the 4-message split plan: `[1]-[3] [4]-[6] [7]-[8] [9]-[10]`.

### 4.3 One duty round

```
prompt = <inlined duty.md + task frame>      (≤ ~30k chars; Windows CLI limit is 32767)
spawn: node <dsh>/lib/bin.js --profile bili-duty --patch <overlay> <prompt>
env:   BILI_DUTY_HOME, PYTHONUTF8=1, PYTHONIOENCODING=utf-8
cwd:   ~/.dsh/bili-duty
stdout/stderr → duty.log (append)
```

Inside the round the model writes the report (`### BV…`), the seen table, the digest,
then sends DMs. **Every outbound message passes the gates in §5.**

---

## 5. Gates — where safety actually lives

All in `patches/mcp_server/patched.py`. Each gate returns `success:false` with a hint;
the model is expected to fix and retry.

### 5.1 Link health (BV case sensitivity)

`BV1Ms411m7Pf` (东方原曲合集) and `BV1ms411m7Pf` (【兽人】I GOT YOU) are **different videos**.
The gate compares the real title against the prose: `LCS(a,b)/min(len) ≥ 0.35`, else refuse.

### 5.2 Delivery gate

`excludeWords` / `bannedUPs` / duration ceiling / play floor, all from one `view` call
(zero extra requests). Duration/play default to **0 = off**. Multi-part collections and
courses are exempt from the duration ceiling. **Never fail-open**: unknown ⇒ block.

### 5.3 Delivery dedup (DMs)

`_delivered_bvids()` = `sent-bvids.txt` ∪ (seen rows `挑了`, **excluding today**) ∪
(report `###` lines, **excluding today's report**).

Why exclude today: the charter's write order is
`report → seen → digest → DM`. If today's rows counted, the gate would see the model's own
just-written rows and reject the entire DM ("all 5 were delivered before"). This actually
happened on 2026-11-18.

`sent-bvids.txt` is appended in `_record_sent()` **only after a successful send**, and is the
only source that can catch a duplicate *within the same day*.

### 5.4 Link completeness

Every `[N]` block must contain a BV id or `bilibili.com`. `_items_missing_link()` uses a
**list** (not a dict — a dict silently overwrites duplicate `[N]` keys).

### 5.5 Numbering uniqueness

`_dup_numbers()` rejects duplicate `[N]` within one message. Split-numbering must continue
across messages (`[4]` after `[3]`), never restart.

### 5.6 Comment dedup + authorship

`bili_reply` refuses when `bvid ∈ _replied_bvids()` (seen rows with status `评论` ∪
`replied-comments.txt`).

**Authorship is enforced in code** (`_verify_owner_comment()`, 2026-12-01). Charter text alone
was not enough: measured against the live feed, **15 of 16 `msgfeed/at` items came from a
*different* user** — one whose handle differs from this account's by a single character.
A model with no author check can and will answer a stranger in public.

`bili_reply` now refuses unless an `x/msgfeed/at` item satisfies **all three**:

1. `item.user.mid == config.json:dmUid` — the key is **`mid`**, not `uid` (`user.uid` is `None`);
2. `{source_id, target_id, root_id} ∩ {rpid, root} ≠ ∅`;
3. the requested `bvid` appears in `item.uri`.

`rpid = 0` is refused outright: it means *post a new top-level comment*, which this account
never does. The `send_comment` branch for it is now unreachable by design.

⚠️ **Never verify against `msgfeed/reply`** ("回复我的"): that feed also contains strangers, and
its semantics are "someone replied to me", not "the owner mentioned me".

If `get_at` fails the comment is **not sent**; the error says it is retryable and the next round
picks it up. Failing open here would mean posting blind.

### 5.7 DM recipient

`bili_send_message` keeps `receiver_uid` for signature compatibility but **does not trust it**.
The recipient comes from `_owner_uid()` = `config.json:dmUid` (falling back to `dmOwnerUid`).
A mismatched or missing UID refuses the send with **zero outbound calls**; the actual
`session.send_msg()` uses the configured value, never the model's.

Why: the DM body is a digest of what the owner likes to watch. One wrong digit would leak his
taste to a stranger.

### 5.8 Metadata is mandatory (no asymmetric fail-open)

Until 2026-12-01 `_delivery_check()` ended with

```python
if checked >= 4 and gate_bad == 0 and title_bad == checked:
    return []          # "all mismatched ⇒ probably my own fault, let it through"
```

That is **asymmetric**: 3 unresolvable links blocked, 4 unresolvable links passed. With
`AUTO_SEND_MSGS=4` and 2–3 videos per message, the passing side is the common case. It also
conflated *network failure* with *wrong title*, which have completely different consequences.

Now: an unresolvable BVID is collected in `unresolved` and **always blocks**, with a hint that
says "not verified — retry later". Likewise, if `_delivery_check()` itself raises, the DM is
refused instead of silently sent with `bad = []`.

### 5.9 Spend guards (cost, not safety)

Two cheap wins added 2026-12-01 (audit P1-②), because the expensive calls were being repeated:

- **`_fetch_meta()` is cached by BV.** In-process dict plus `meta-cache.json` (6 h TTL, ≤ 400
  entries, oldest evicted first). One BV used to be re-fetched by the link check, the delivery
  gate and the model's own inspection. `fresh=True` forces a re-read. Cache write failures are
  swallowed — a cache must never break a send.
- **`_spend_guard(bvid, tool)`** blocks `bili_subtitle` / `bili_danmaku` / `bili_cover` /
  `bili_frames` for BVs already in `_delivered_bvids() ∪ _replied_bvids()`. It returns a
  `{"skipped": true, "reason": …}` payload, **not** an error: the model should move on, and the
  round costs one JSON string instead of a transcript or a vision call.
  List-returning tools wrap it in `_text_only()` so the return shape is unchanged.

Neither guard changes what may be *sent*; they only stop re-buying the same information.

---

## 6. Self-healing layers

Upstream plugin reinstallation silently reverts all of these to stock. `spawn_round()`
re-checks every layer **before each round**:

| Layer | Function | Symptom when broken |
|---|---|---|
`mcp_server.py` is the patched build | `ensure_mcp_patched()` | all of §5 disappears; DM 400s / duplicates return; `sent-bvids.txt` stops growing |
`profiles/bili-duty/cordis.patch.yml` has `workflow-worker-thread: disabled: true` | `ensure_duty_profile()` | round dies at boot: `1 entry did not activate / pending (waiting for service: subagents)` |
same file has `- id: settings / config.path: …/duty-settings.yaml` | `ensure_duty_profile()` (2nd check, added 2026-12-01) | **silent**: rounds still run and DMs still arrive, but the round reads the *main session's* settings ⇒ `agent-default-model` falls back to a route without vision ⇒ `bili_cover` / `bili_frames` skip images with `model_no_image`. Also `AUTH: 403 当前网络环境不支持` if the fallback route is blocked |
`headless-overlay.yml` `BILI_MCP_TOOLS` includes `bili_received_at_and_likes`, `bili_reply` | `ensure_overlay_tools()` | model literally cannot see @-mentions; it writes "tool unavailable" in the report |
`headless-overlay.yml` has `- id: workflow-worker-thread / disabled: true` | `ensure_overlay_tools()` (added 2026-12-16) | **silent, then fatal**: the plugin rewrites the *profile* with a stock 96-line copy on its own startup, dropping the entry ⇒ every round dies at `plugin tree failed to load: … pending (waiting for service: subagents)`. The overlay is applied last and the plugin never rewrites it, so the disable must live in **both** places |
DM dedup bookkeeping | `sent-bvids.txt` | duplicates delivered (see §5.3) |

**Two silent killers, both observed in production** (2026-12-05 → 12-16, ~11 days with zero
delivery and no complaint from the system):

1. The profile entry above was rewritten away by the plugin ⇒ every round failed at boot.
2. `duty-settings.yaml` pinned a model the API key had lost access to
   (`type: team_model_access_denied`) ⇒ every round that *did* boot died at the model call.

Both are now covered: the overlay carries the disable, and a give-up **sends a DM** (§4.2).
The DM path is plain Bilibili HTTP, so it still works while the model route is dead — that is
the whole point of alerting this way instead of logging.

All four layers run `spawn_round()` → `ensure_*()` before every round, but they only fix what
they are told to fix. **To ask "what state is this machine actually in?", run the preflight:**

```powershell
& $py -X utf8 bili-profile/自检.py          # read-only report
& $py -X utf8 bili-profile/自检.py --fix    # also re-copy the three mcp_server.py copies
```

It checks 12 things in one pass (patch-set fingerprints, all three live `mcp_server.py` copies,
the installed `index.js`, both profile entries, the overlay whitelist **and** the overlay's
`workflow-worker-thread` disable, `config.json:dmUid`, and `delivered.jsonl` integrity) and
exits non-zero on any FAIL. It exists because the individual self-healing functions are
*reactive and silent*: on 2026-12-01 an audit found three simultaneous drifts that no error
message had ever mentioned.

**Diagnostic shortcut**: `node <dsh>/lib/bin.js --profile bili-duty --patch <overlay> "reply OK only"`
(exposed as `_dev/_手动跑最小轮.py`). Exit 0 + `OK` means the profile loads; any stderr means
the deployment is broken, independent of content logic.

---

## 7. Code map

| Path | Lines | Responsibility |
|---|---|---|
`bili-profile/评分.mjs` | ~830 | DM parsing, keyword extraction, demotion, buffer learning, follow-ups, report block |
`bili-profile/私信控制台.py` | ~1.9k | DM scan loop (two locks), command dispatch, chat rounds, receipt-based scheduled delivery, self-healing |
`bili-profile/托盘控制台.py` | ~1k | tkinter UI + tray icon, 15 s poller, host start/stop, button state machine |
`bili-profile/对账补记.mjs` | ~190 | reconcile `seen.md` → `out/<date>.md`, title verification |
`bili-profile/偏好.mjs` | ~92 | render PREFS block into `duty.md` |
`bili-profile/更新画像.mjs` | ~263 | favourites → topic distribution vs `BASELINE.json` |
`bili-profile/深页抽样.mjs` | ~230 | uniform page sampling → interest lifespan |
`bili-profile/刷视频账单.mjs` | ~299 | token/cost from DSH session logs (peak/off-peak pricing) |
`bili-profile/选片对比.mjs` | ~140 | **the ruler for ranking changes**: ratings / unique videos / cost per video (§9) |
`bili-profile/自检.py` | ~230 | **deployment preflight** — 12 checks; `--fix` re-copies `mcp_server.py` |
`bili-profile/自启动.py` | ~290 | **logon autostart** for tray **and** scan daemon: `--status` / `--install` / `--start` / `--stop` / `--uninstall` (§9) |
`patches/mcp_server/patched.py` | ~2.6k | **the gates**; keep in sync with the three live copies |
`patches/index_js/patched.js` | ~3.1k | report-truncation fix + `mcpWhitelist()` |
`patches/应用补丁.py` | — | sha256-driven apply/check/revert; also emits the launcher `.vbs` |
`patches/生成补丁集.py` | — | regenerate `patched.*`, `.patch`, `SHA256.txt` from an upstream tarball |

Key constants:

| Where | Constant | Value |
|---|---|---|
`私信控制台.py` | `DM_LIMIT` / `MAX_CHUNKS` | 480 chars / 4 chunks |
`私信控制台.py` | `ASK_TIMEOUT_H` | 24 |
`私信控制台.py` | `GIVE_MAX` / `GIVE_COOLDOWN_MIN` | 10 / 5 |
`私信控制台.py` | `AUTO_SEND_TIMES` / `_PER` / `_MSGS` / `_GRACE_MIN` | `["11:30","21:30"]` / 10 / 4 / 90 |
`评分.mjs` | `SCORE_MIN` / `SCORE_MAX` / `SUPER` / `TERRIBLE` | −1 / 11 / 11 / −1 |
`评分.mjs` | `KW_CAP` / `LEARN_MIN` | 24 / 3 |

---

## 8. Invariants — do not break these

1. `out/<date>.md` must keep exactly one `### BV…` line per picked video, at line start.
   The host derives quota from it; `对账补记.mjs` repairs drift but cannot reconstruct lost text.
2. `对账补记.mjs` **must insert before the first `## 投递`** — the host truncates everything
   after that marker on the next round.
3. `seen.md` row shape must stay `| date | BV | title | up | status |`.
4. `config.json:keywords` is the only way to steer search. `KW_CAP=24`.
5. A round must never block the console; delivery must never be synchronous.
6. `评分.mjs` must stay idempotent (both `msgKey` and `bvid|date|score`).
7. `mcp_server.py` live copies must be byte-identical to `patches/mcp_server/patched.py`
   (the plugin overwrites the home copy from the package copy when they differ).
8. `bili-duty` profile must stay minimal-privilege: no `fs`, no `tool-bash`, no `web`,
   no `subagent` — **and** `workflow-worker-thread` must be disabled (§6).
9. Times are **Beijing (UTC+8)** everywhere user-facing; `seen.md` dates are local dates.
10. Nothing user-private in git (§0.9).

---

## 9. Recipes

### Change delivery time / volume
Edit `AUTO_SEND_TIMES`, `AUTO_SEND_PER`, `AUTO_SEND_MSGS` in `私信控制台.py`;
update the assertion in `测控制台.py` §10; then **restart the tray** (it caches the module).

### Change what gets recommended
Two orthogonal knobs:
- `config.json:keywords` — search entry points (persisted, re-read each round).
- `duty.md` §"他偏好的口味" — selection criteria in prose (re-read each round, no restart).

Prefer `duty.md` for taste ("technical + interesting"), `keywords` for coverage.

### Add a new gate
1. Add the helper + check in `patches/mcp_server/patched.py`.
2. Copy to **all three** live locations, or rely on `ensure_mcp_patched()`; then
   `python bili-profile/自检.py` should report three matching copies.
3. `python bili-profile/_dev/_刷新补丁指纹.py` (or `patches/生成补丁集.py`) to refresh
   `.patch` + `SHA256.txt`.
4. Add assertions to `bili-profile/测出站闸.py` (outbound rules) or `测去重.py`/`测闸门.py`
   (they drive `patched.py` directly).
5. `mcp_server.py` is re-read each round ⇒ **no host restart needed**.

### Compare selection changes
Before touching ranking or keywords, record a baseline; otherwise "it feels better" is all you have.

```powershell
node bili-profile/选片对比.mjs --days 7        # human readable
node bili-profile/选片对比.mjs --days 7 --json # machine readable
```

It reports the three numbers the 2026-12-01 audit asked for: **ratings** (count / mean / 11 / −1),
**unique videos delivered** (from `delivered.jsonl`), and **cost per delivered video**.
⚠️ Cost comes from `刷视频账单.mjs --json --all`, which has **no per-day window** — so cost and
its denominator are both all-time, while the ratings/delivery block is windowed. The script says
so in its output; do not mix the two.

### Check the deployment
```powershell
& $py -X utf8 bili-profile/自检.py          # 12 checks, exits non-zero on FAIL
& $py -X utf8 bili-profile/自检.py --fix    # + re-copy the mcp_server.py copies
```
Run it after any `dsh plugin` operation, before blaming content logic for missing DMs.

### Autostart after logon
Two things start at logon now (§4.1 explains why the daemon exists):

```powershell
& $py -X utf8 bili-profile/自启动.py --status     # both items: installed? running?
& $py -X utf8 bili-profile/自启动.py --install    # install both
& $py -X utf8 bili-profile/自启动.py --start      # start both NOW (no reboot needed)
& $py -X utf8 bili-profile/自启动.py --stop       # stop the daemon (tray: use its menu)
& $py -X utf8 bili-profile/自启动.py --uninstall
```

| item | what it is | launcher | pid file |
|---|---|---|---|
`tray` | 托盘控制台 — status window, host start/stop | `启动控制台.vbs` | `tray.pid` |
`daemon` | `私信控制台.py --daemon` — resident 15 s scan | `控制台守护.vbs` | `console-daemon.pid` |

Each item first tries a scheduled task (`DSH-BiliTray` / `DSH-BiliConsole`, ONLOGON + 30 s
delay) and falls back to a Startup-folder shortcut (`刷B站控制台.lnk` / `刷B站扫描守护.lnk`)
when `schtasks` is refused — creating an ONLOGON task needs elevation on some machines, the
shortcut needs none. Both launchers are `wscript` `.vbs` (UTF-16 LE + BOM), never a bare
python (§12: this venv's `pythonw.exe` is a console binary and would flash a black window).

⚠️ `schtasks /delay` takes **`mmmm:ss`**, not `hh:mm:ss` — `0000:30` is 30 seconds.
⚠️ `tray.pid` / `console-daemon.pid` hold a **bare pid string**, not JSON.

### Change `index.js` behaviour
Edit `patches/index_js/patched.js` (4-space indent), `node --check`, deploy to the package,
refresh the fingerprint, **restart the DSH host** (host loads it at boot).

### Add a DM command
`private控制台.py`: write `cmd_xxx(args)`, register in `cmds()`, add a line to `cmd_help()`
(keep it ≤460 chars total and ≤26 display columns per line — the help is sent as a single
DM), then add assertions to `测控制台.py`.

### Restore a clobbered deployment
```
python patches/应用补丁.py --check        # shows applied / ready / conflict per file
python patches/应用补丁.py                # applies where sha matches upstream base
```
If it reports `conflict`, the upstream changed: regenerate with `生成补丁集.py`.

---

## 10. Known failure modes

| Symptom | Cause | Fix |
|---|---|---|
No DMs for days, but console log says "started round pid …" | profile missing `workflow-worker-thread: disabled` ⇒ plugin tree fails at boot | `ensure_duty_profile()`, or rebuild profile from `patches/cordis.patch.yml` |
`dsh: AUTH: 403 {"code":403,"message":"当前网络环境不支持"}` | profile lost its `settings` pointer ⇒ falls back to a user-level model route that is blocked | restore `- id: settings / config.path` in the profile patch |
DMs rejected with "all N were delivered before" though nothing was sent | dedup counted today's own report/seen rows | keep the "exclude today" rule (§5.3); rely on `sent-bvids.txt` |
Duplicate videos across days | `sent-bvids.txt` not written (gate missing ⇒ plugin reinstall) | `ensure_mcp_patched()` |
Same video commented several times | `bili_reply` had no dedup | §5.6; also check `replied-comments.txt` |
DM items without links / duplicated `[N]` | model trimmed URLs to fit 500 chars; batch split renumbered | gates §5.4/5.5 + keep `AUTO_SEND_PER` per message ≤ 4 |
`/help` printed the old text | the tray process caches `私信控制台.py` at import | **restart the tray** (scheduled tasks do pick up new code, but they lose the lock race) |
Round runs but writes nothing to `out/` | round died (see boot errors) — the console's `spawn_round` swallows it into `duty.log` | check `duty.log` tail, or run the minimal round (§6) |
Report keeps only the first round of each day | upstream `writeRoundNotesToReport()` truncation, **or** the `index.js` patch was never installed | run `自检.py`: if the installed `index.js` equals `base-2.3.1.js`, deploy `patched.js` and **restart the host**; keep `对账补记.mjs` running as belt-and-braces |
Round produces reports and DMs, but nobody ever answers the owner's @-mentions | `bili_reply` refused because no `msgfeed/at` item has `user.mid == dmUid` — often the owner *replied to* our comment (lands in `msgfeed/reply`, which is deliberately not trusted), or the model passed a `source_id` it invented | check the tool's returned `error`; the model must copy `source_id`/`target_id` verbatim from `bili_receive_at_and_likes` |
A valid DM is refused with "查不到元数据 ⇒ 没核过" | `_delivery_check()` could not resolve a BVID (network, or the BV is mistyped) | this is the intended fail-closed behaviour since §5.8 — the round should retry; if it repeats, check the BV against the real title |
The tracked `.patch` no longer reproduces the shipped file | `patched.py` was edited without refreshing fingerprints | `python bili-profile/_dev/_刷新补丁指纹.py`, then `自检.py` must show green |
A scheduled slot produced no DM, and the console log shows "已起一轮" but nothing else | before 2026-12-01 the slot was marked delivered at spawn time, so this was silent and permanent for the day | check `console.log` for "没有投递回执 / 只送出 k/10"; with receipts in place the next tick retries up to `AUTO_SEND_MAX_TRIES`. If it keeps failing, the round itself is broken — run the minimal round (§6) |
A slot was retried 3 times and gave up | every spawned round died before delivering anything (403 / plugin tree / network) | `duty.log` tail; the give-up is logged once and the slot stays **un**confirmed, so `/status` still reports the truth |
`选片对比.mjs` prints "账单拿不到" | `刷视频账单.mjs` timed out or its JSON failed | re-run; it now prints the concrete reason instead of silently skipping |
Rounds fail at boot with `plugin tree failed to load: … pending (waiting for service: subagents)` **right after** the DSH host or tray was (re)started | the plugin rewrote `profiles/bili-duty/cordis.patch.yml` with its stock 96-line copy, dropping both self-heal entries | nothing to do by hand now — the overlay carries the disable and `ensure_overlay_tools()` re-adds it; if it persists, `自检.py` will name the missing piece |
Every round dies at the model call with `type: team_model_access_denied` | `duty-settings.yaml` pins a model the API key no longer has (`/v1/models` is the source of truth) | edit `agent-default-model` in `duty-settings.yaml`; pick a model that declares `input: [text, image]` or the "look at the picture" tools degrade silently |
Tray does not come back after a reboot | no autostart entry (only the DM-scan task self-re-arms) | `& $py -X utf8 bili-profile/自启动.py --install`; check with `--status` |

---

## 11. Testing

Offline, no network, no real DMs. Total ≈ 348 assertions.

```powershell
$py = "$env:USERPROFILE\.dsh\bili-duty\.venv\Scripts\python.exe"
node bili-profile/测评分.mjs
node bili-profile/测降权.mjs
node bili-profile/测归属.mjs                # `3=10` → 哪个 BV（delivered.jsonl 归属）
node bili-profile/测报告不被砍.mjs          # ⚠️ reads the INSTALLED index.js, not the repo copy
& $py -X utf8 bili-profile/测控制台.py     # includes scheduled-delivery + help layout
& $py -X utf8 bili-profile/测投递.py       # 起过轮 ≠ 送到手（回执 / 补发 / 放弃）
& $py -X utf8 bili-profile/测去重.py       # drives patches/mcp_server/patched.py directly
& $py -X utf8 bili-profile/测追问.py
& $py -X utf8 bili-profile/测闸门.py
& $py -X utf8 bili-profile/测出站闸.py     # recipient / authorship / metadata / ledger / cache
& $py -X utf8 bili-profile/测无窗口.py     # 静态：不许有会弹控制台的子进程 / vbs 必须隐藏
& $py -X utf8 bili-profile/测托盘.py
```

Notes:
- `测报告不被砍.mjs` resolves the target through `BILI_PLUGIN_INDEX` or the **installed**
  `~/.dsh/profiles/web/node_modules/dsh-bili-scroll/index.js`. It therefore fails 2 of its
  9 checks whenever the `index.js` patch is not deployed — that is a real deployment signal,
  not a flaky test. (Overriding it to point at `patches/index_js/patched.js` tests the patch
  itself and will pass; do that only when you are editing the patch.)
- `测归属.mjs` sets `BILI_SCORING_HOME` to a temp dir **before** dynamically importing
  `评分.mjs` (a static `import` would be hoisted and read the wrong home), then feeds it
  hand-written `delivered.jsonl` fixtures. Its key regression: a reply timestamped *before*
  every delivery must yield `null`, not the newest batch.
- `测投递.py` stubs `spawn_round` / `duty_busy` / `now_bj` and drives `maybe_auto_send` with a
  **fake clock** (that is why the retry gap is timed with `now_bj().timestamp()` — `time.time()`
  cannot be faked and made the cooldown untestable). It writes real `delivered.jsonl` fixtures
  into a temp home and asserts on spawn counts, so "no receipt ⇒ retry" and "partial ⇒ top up"
  are measured, not assumed.
- `测去重.py` sets `BILI_DUTY_HOME` to a temp dir **before** importing `patched.py`.
- `测出站闸.py` stubs `session.get_at` / `session.send_msg` / `comment.send_comment` /
  `_fetch_meta` and asserts on **call counts**, so "zero outbound" is actually measured.
  Its `reset()` also deletes `sent-bvids.txt` / `delivered.jsonl` so cases stay independent.
- `测托盘.py` builds real `tk.Button`s and calls the unbound `App.sync_buttons()`;
  it never instantiates `App` (that would start the poller and spawn rounds).
- `测控制台.py` forces `SIMULATE` so `/give` never spawns a real round.

---

## 12. Environment quirks (Windows)

| Quirk | Consequence | Rule |
|---|---|---|
**Line endings differ per file** | rewriting a CRLF file with LF produces a 1600-line diff | `托盘控制台.py` and `私信控制台.py` are **CRLF**; `.mjs`, `README.md`, `测去重.py`, `patched.py` are **LF**. When editing a CRLF file: read bytes → normalize to LF → edit → write back as CRLF. |
**UTF-8 without BOM only** | BOM breaks `JSON.parse` and Python `ast.parse` | never use PowerShell `Set-Content -Encoding utf8` on repo files |
**PowerShell mangles inline Python** | `python -c "…"` loses quotes, eats `\n`, breaks f-strings | write a `.py` file under `_dev/` and run it instead |
**Console-subsystem `pythonw`** | this uv venv's `pythonw.exe` **is** a console binary ⇒ a black window appears | launch via `启动控制台.vbs` (`wscript` + `Run(cmd,0,…)`); the app also re-execs itself with `CREATE_NO_WINDOW` |
**A console-less parent makes children pop a window** | once the parent has no console (pythonw / CREATE_NO_WINDOW), **any** console-subsystem child gets a fresh black window unless you say otherwise | every spawn passes `creationflags=CREATE_NO_WINDOW`; `os.system`/`os.popen` are banned (§0.11). Enforced by `测无窗口.py` |
**wscript raises a modal dialog on error** | a launcher that fails pops a box — every minute, if it's the scheduled task | every launcher `.vbs` starts with `On Error Resume Next` after `Option Explicit` |
**`os.kill(pid, 0)` kills processes on Windows** | it is `TerminateProcess` | use `OpenProcess` + `GetExitCodeProcess` |
**Windows CLI limit 32767 chars** | a long charter in the prompt fails to spawn | `build_give_prompt()` budgets 30 000 and truncates the charter |
**Timezone** | upstream logs UTC, users think Beijing | convert with `+08:00`; `dayKey`/`seen.md` use local dates |

---

## 13. Do not

- Do not call `dsh plugin add` for the upstream plugins and assume it worked: it does **not**
  update `pnpm-lock.yaml`, so the next host start prunes the package and reverts the config.
  Prefer `pnpm add <pkg>` then append the name to `dsh.profile.bundles` manually.
- Do not re`/give` while a round is running (`duty_busy()` guard exists for this).
- Do not widen the duty profile to "make things work".
- Do not add a second pending follow-up question.
- Do not let the model decide dedup or link completeness — enforce in code.
- Do not spawn a subprocess without `creationflags=CREATE_NO_WINDOW` (§0.11). In particular do
  not use `os.system` / `os.popen`, and do not "fix" a missing window by renaming the
  interpreter — this venv's `pythonw.exe` is a console binary too.
- Do not ship a launcher `.vbs` without `On Error Resume Next` / window style 0.
- Do not commit `_dev/`, `local.json`, `duty.md`, `persona.md`, `画像*.md`, `*.vbs`, or
  session exports (`dsh-session-*.zip`).

---

## 14. Ownership

- Upstream: `dsh-bili-scroll` and `dsh-video-storyboard` (separate repos, MIT).
- This repo: the operational layer + the two patches, MIT.
- `duty.md`, `persona.md`, `config.json` and everything in `~/.dsh/bili-duty/` belong to the
  account owner and are expected to be hand-edited.
