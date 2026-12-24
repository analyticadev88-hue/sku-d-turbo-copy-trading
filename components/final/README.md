# SkuD Turbo MT5 Bridge

This deployment has three distinct parts:

- **Mentor EA:** runs on the mentor's laptop (or on a bridge-provisioned mentor
   terminal on the VPS) and publishes that account's trade events to the HTTPS
   bridge.
- **Python bridge:** runs on the VPS, receives events, manages portable student
   (and optionally mentor) terminals, and queues events for each student account.
- **Student EA:** runs inside every VPS student terminal and executes queued
   events on that logged-in student account.

There is no separate "Bridge EA." The EA deployed to each VPS student profile is
`SkuDTurboStudentEA`. MT5 passwords are currently stored unencrypted in the
bridge SQLite database and terminal startup files. Use demo accounts on a
controlled VPS only.

## VPS layout

- Bridge files and scripts: `C:\skud\final`
- Master MT5 template: `C:\skud\mt5-master`
- Student portable terminals: `C:\skud\terminals\SlotNNN`
- Bridge database: `C:\skud\final\data\skud.sqlite3`
- Persistent DPAPI bridge key: `C:\ProgramData\SkuD\bridge-key.dpapi`
- Public bridge URL: `https://<SKUD_BRIDGE_HOST>` (default `skud.toporapula.dev`)
- Website: `https://skudturbo.vercel.app`

`start-bridge.ps1` and `start-all.ps1` use these paths by default. Optional
`SKUD_TERMINAL_MASTER`, `SKUD_TERMINALS_DIR`, `SKUD_EA_SOURCE`, and
`SKUD_CHART_TEMPLATE` environment variables override them — but all four EA and
chart variables are **auto-discovered** when unset (or when they point at a
missing file): the bridge finds `SkuDTurboStudentEA.ex5` /
`SkuDTurboMentorEA.ex5` in the master terminal's `MQL5\Experts` and locates the
saved chart profiles by scanning `MQL5\Profiles\Charts` for the chart that has
each EA attached. It prints what it found at startup. Set the variables only to
override the discovery. Mentor-hosted terminals use three additional optional
variables: `SKUD_MENTOR_EA_SOURCE` (compiled `SkuDTurboMentorEA.ex5`) and
`SKUD_MENTOR_CHART_TEMPLATE` (a chart profile with the Mentor EA attached).
Managed mentor terminals receive `SKUD_BRIDGE_KEY` in the EA's `BridgeKey`
input. A manually managed Mentor EA uses the same platform key; there is no
separate mentor token.

The public hostname is controlled by the `SKUD_BRIDGE_HOST` environment
variable (Caddyfile; falls back to `skud.toporapula.dev`). The app never talks
to an IP directly — it uses `SKUD_BRIDGE_URL` on Vercel — so moving servers is
a DNS change, not a code change.

## 0. Moving to a new VPS (or changing the bridge IP / hostname)

The only things that tie this system to a server are the DNS A record and the
files on the machine. To move (e.g. old VPS → new VPS):

1. **New VPS**: upload this folder, then run
   `powershell -ExecutionPolicy Bypass -File .\setup-new-vps.ps1 -BridgeHost <hostname>`.
   It creates the layout, checks Python, downloads Caddy, opens firewall 80/443,
   persists `SKUD_BRIDGE_HOST`, and prints a fresh **bridge key**.
2. **DNS**: point the A record for `<hostname>` at the new VPS public IP
   (or pick a new hostname for a new project — `setup-new-vps.ps1` takes any).
   Wait for propagation.
3. **Vercel**: set `SKUD_BRIDGE_URL=https://<hostname>` and `SKUD_BRIDGE_KEY`
   to the new key; redeploy. Nothing else in the app changes.
4. **EAs**: the new bridge has a new key — recompile `SkuDTurboStudentEA.mq5`
   with the new `EaToken`, and re-register mentors (old tokens are hashed in
   the old database and are invalid here). Optionally copy `data\skud.sqlite3`
   from the old VPS to keep enrolled accounts.
5. Follow sections 1-6 below for the MT5 master terminal, EA compile, and
   mentor/student verification, then cut over by pointing DNS.

For a completely fresh project on a different IP: same steps — the hostname
and key are the only variables; the repo needs no edits.

## 1. Prepare the master MT5 terminal

Copy the installed MT5 terminal into the SkuD master directory once:

```powershell
New-Item -ItemType Directory -Force C:\skud\mt5-master | Out-Null
robocopy "C:\Program Files\MetaTrader 5" "C:\skud\mt5-master" /E
```

Open it in portable mode:

```powershell
& C:\skud\mt5-master\terminal64.exe /portable
```

Log in to a Deriv demo account to cache the server, then log out. Keep this
master terminal separate from student terminals. Do not place it under the
student slots directory.

## 2. Initialize the key, then prepare the Student EA template

1. From `C:\skud\final`, initialize the persistent key without starting the
   bridge or requiring a compiled EA:

   ```powershell
   .\start-bridge.ps1 -InitializeKey
   ```

   Copy the printed key into Vercel as the server-only `SKUD_BRIDGE_KEY`. Never
   put it in a `NEXT_PUBLIC_` variable or source control. The key is saved under
   `C:\ProgramData\SkuD` for the current Windows account; keep using that same
   account to run the bridge. This is a one-time setup; normal bridge starts
   reuse the same saved key. Do not put `EaToken` in `.env.example`.
2. Copy `SkuDTurboStudentEA.mq5` and `SkuDTurboStudentCore.mqh` to
   `C:\skud\mt5-master\MQL5\Experts`. Open `SkuDTurboStudentEA.mq5` in
   MetaEditor, enter the bridge key in its `EaToken` input, and compile with
   **F7**. Confirm
   `C:\skud\mt5-master\MQL5\Experts\SkuDTurboStudentEA.ex5` exists.
3. In the master terminal's Tools > Options > Expert Advisors, enable WebRequest
   and add `http://127.0.0.1:8765`. If hosting mentor terminals on the VPS, also
   add `https://skud.toporapula.dev`. Attach `SkuDTurboStudentEA` to a chart,
   set `BridgeUrl` to `http://127.0.0.1:8765`, and enable Algo Trading.
4. Save the chart profile as `SkuD`, then close the master terminal. Confirm
   `C:\skud\mt5-master\MQL5\Profiles\Charts\SkuD\chart01.chr` exists.
5. Start the full bridge with `C:\skud\final\start-bridge.ps1` or start both
   Caddy and bridge with `C:\skud\final\start-all.ps1`. Normal startup now
   requires the compiled Student EA and saved chart to prevent starting empty
   student terminals.

The Python bridge copies the master terminal's Expert Advisors WebRequest
settings into each managed terminal before launch and includes them in the
slot's `/config` startup file, alongside that account's login details. This is
necessary because the explicit startup file must also carry the WebRequest
allowlist. Keep the master terminal closed after changing these settings so MT5
has saved them. Use `.\start-bridge.ps1 -RefreshTerminals` to refresh managed
terminals whose student mentor is ready. This briefly interrupts EA monitoring,
but does not close positions held by the broker. Running student terminals are
preserved when their mentor is not ready. Do not add account credentials to the
master profile.

On bridge startup, active mentor terminals are brought up before student
terminals, even when `SKUD_BOOT_ORDER=desc` is set. The bridge clears each
terminal's connected/trading flags on startup and after a terminal restart,
while retaining the actual `last_seen` timestamp. Admin status therefore stays
pending or stale until that terminal's EA sends a new heartbeat; an old
heartbeat is never presented as a fresh connection.

Student terminals launch only after their assigned mentor process is running
and its EA has sent a fresh connected heartbeat from the configured broker
server, including a fresh balance report. The balance may be zero. Students
that are not already running remain deferred and are retried during normal
bridge reconciliation; once the mentor is ready, the student terminal launches
automatically. If the mentor goes offline later, running student terminals are
left alone, but new student launches and restarts are blocked until the mentor
is ready again. Status endpoints report `waiting_for_mentor` with the reason.

Before starting a managed terminal that is not already running, the bridge
replaces the slot's contents with a clean copy of the current master template
(`terminal_manager.refresh_slot_from_master`). This refreshes MT5 options and
terminal files while removing the previous account's local state, so every
launch behaves like a fresh MT5 install fed by the master. Slot folders are
disposable — deleting `C:\skud\terminals\Slot*` manually is safe and they are
re-created from the master on the next launch. The slot's own `startup.ini` is
rewritten at launch; the master's `startup.ini` is never copied.

Chart profile convention: save the profile on the master terminal **once** with
all Deriv charts the Student EA should report (the EA covers 30 forex/metal
symbols plus 19 synthetic indices by their MT5 full names). The bridge copies
the chart into every slot under its own profile name (`Charts\SkuD` for
students, `Charts\Mentor` for the mentor account) and launches MT5 with
`/profile:<name>`, so each terminal deterministically opens the right chart —
MT5 never restores whatever profile was last active in the master. The bridge
rewrites `EaToken` / `BridgeKey` inside the copied `.chr` at launch, migrating
legacy `MentorToken` settings so the chart cannot retain stale credentials. Disconnecting an
account (bridge `…/deactivate`) stops the terminal **and** wipes the slot's
saved charts, so the next login starts from a fresh template chart.

## 3. DNS, Caddy, and firewall

The Caddyfile serves `{$SKUD_BRIDGE_HOST:skud.toporapula.dev}` and proxies to
`127.0.0.1:8765`. Its A record must point at the VPS public IP (see section 0
when moving servers). Keep the existing
JoeMoney hostname `bridge.toporapula.dev` unchanged. Allow inbound TCP 80 and
443 in Windows Firewall and the VPS provider firewall; do not expose port 8765.

The DNS zone must authorize Caddy's certificate issuer. Add
`CAA 0 issue "letsencrypt.org"` alongside existing CAA records if it is not
already allowed. Place `caddy.exe` in `C:\skud\final`, `C:\Caddy`, or on PATH.

Check the bridge after startup:

```powershell
Invoke-RestMethod https://skud.toporapula.dev/health
```

The unauthenticated account endpoint should return `Unauthorized` in a browser;
that is expected. The health endpoint should return `status: ok`.

## 4. Vercel server environment

Set these **server-only** variables on the `skudturbo.vercel.app` Vercel project,
then redeploy. Keep the bridge key and mentor setup code private.

```text
SKUD_BRIDGE_URL=https://skud.toporapula.dev
SKUD_BRIDGE_KEY=<same key used by bridge and EA>
SKUD_DEFAULT_MENTOR_ID=mentor-skud-01
SKUD_ALLOW_DEMO_STUDENT_ENROLLMENT=true
SKUD_ALLOW_LIVE_STUDENT_ACCOUNTS=false
SKUD_MENTOR_SETUP_CODE=<separate long random operator code>
```

Never enable live student accounts for this pilot. The bridge key is server-only;
student account submissions are controlled by the enrollment and live-account
flags above. Add user authentication and per-account approval before opening
enrollment to the public.

## 5. Start the SkuD services

Allow inbound HTTP and HTTPS in Windows Firewall if the VPS firewall does not
already allow them:

```powershell
New-NetFirewallRule -DisplayName "SkuD Caddy HTTP" -Direction Inbound -Protocol TCP -LocalPort 80 -Action Allow
New-NetFirewallRule -DisplayName "SkuD Caddy HTTPS" -Direction Inbound -Protocol TCP -LocalPort 443 -Action Allow
```

Then start both services from the uploaded folder:

```powershell
Set-Location C:\skud\final
.\start-all.ps1
```

Keep the Caddy and bridge windows open. The master terminal is a template only;
leave it closed while student slots are operating. Do not run `start-all.ps1` a
second time while services are already running.

### Read-only MT5 balance checks and server health

The admin app's **Health** tab reads a cached bridge snapshot. Host CPU, memory,
and disk are sampled in a background thread every 30 seconds; the running
terminal count is scanned every five minutes. The HTTP request only returns the
last completed snapshot. The scan also counts duplicate logins across managed
slots. These metrics do not include account credentials or trade details.

The read-only balance checker starts automatically when the bridge's Python
environment can import the Windows `MetaTrader5` package. The launcher reports
the exact Python executable it uses. Install the package into that interpreter
before starting `start-bridge.ps1` (for example, `python.exe -m pip install
MetaTrader5`, or `py.exe -3 -m pip install MetaTrader5` when the launcher uses
the Python launcher). If it is unavailable, the bridge continues and prints the
matching install command, but the checker will not run.

It considers all active, unpaused student accounts after the EA heartbeat has
been stale for 90 seconds, checks at most three already-running managed
terminals per 30-second pass, and retries an account no more often than every
two minutes. Its balance is stored separately and is used by client status for
up to five minutes. A probe confirms a recent MT5 login and balance; it does not
prove that the EA can copy trades or set `copying_ready`. The client continues
to show **Connected** when either the probe confirms the broker login or the
last EA heartbeat confirmed a connection. Copier readiness and its explanation
are shown in the admin's Connected view, not on the client dashboard.

The MetaTrader5 Python API's `initialize()` can start a terminal if the detected
terminal exits between the process check and the API call; the checker does not
request a launch and checks the exact slot first, but this race cannot be ruled
out by the Python API. Do not treat a broker login or balance as proof that the
EA can copy trades.

### Deploying a bridge-only update without restarting MT5

The `admin` branch's `components\final` directory is the VPS bridge bundle.
The website/client app is deployed separately from the main branch. For a
Python bridge or PowerShell-only update:

1. Stop only the bridge PowerShell window with **Ctrl+C**. Do not close the
   terminal windows and do not use `-RefreshTerminals`.
2. Copy the updated `components\final` files over `C:\skud\final`. Preserve
   `C:\skud\final\data\skud.sqlite3`; keep the MT5 master, terminal slots, and
   DPAPI key in their existing locations.
3. Start `.\start-bridge.ps1` again. The bridge starts its listener immediately
   and serves requests while background recovery runs. Recovery detects
   already-running logins and leaves those terminals alone; it only launches
   active accounts whose terminals are not running. A bridge restart does not
   close broker positions.
4. Caddy does not need a restart for a bridge-only update. If Caddy itself or
   its configuration changed, restart only its PowerShell window; MT5 terminals
   do not depend on Caddy for their local bridge polling.

The admin app's **Connected** view lists active bridge terminals across roles;
client-to-login ownership remains stored in its Prisma database. Apply the
tracked Prisma migration to the production database before deploying that app
update. Older bridge accounts will appear as unassigned until their client
reconnects; their owner cannot be inferred safely from the bridge's existing
login records.

This does not update the EA already loaded by running terminals. If the compiled
EA, chart template, or MT5 WebRequest settings changed and must take effect in
existing slots, intentionally restart them with
`.\start-bridge.ps1 -RefreshTerminals`. That briefly interrupts monitoring,
although positions remain open at the broker.

Bridge console output is quiet by default: startup/recovery and actual errors
are logged, while routine successful EA polling requests are omitted. Set
`$env:SKUD_HTTP_ACCESS_LOG = '1'` before running `start-bridge.ps1` to enable
per-request access logs for diagnosis. Set `SKUD_LOG_LEVEL=DEBUG` to include
terminal template/slot details; return to `INFO` for normal operation.

The bridge applies SQLite schema creation and migrations once per database path
at startup, rather than repeating them for every API request. Account and
mentor-list endpoints also fetch their status/count data in joined queries.

Run the read-only audit at any time:

```powershell
Set-Location C:\skud\final
.\audit-vps.ps1
```

### Diagnosing Windows desktop-heap exhaustion

Windows desktop heap is a per-desktop resource, not a configurable MT5 instance
cap. First run the diagnostic from an elevated PowerShell window on the VPS:

```powershell
Set-Location C:\skud\final
.\desktop-heap.ps1
```

It reports the current `SharedSection` values, MT5 process count, and recent
System log Win32k event 243 entries. Microsoft recommends changing desktop heap
only when exhaustion is evidenced; for terminals running in the interactive VPS
desktop, the second value controls the interactive heap and must not exceed
20480 KB. The third value is for non-interactive window stations. This script
does not change that value or session 0.

If event 243 confirms exhaustion and the interactive value is below 20480 KB,
the opt-in command backs up the SubSystems registry key under
`C:\ProgramData\SkuD\backups`, asks for confirmation, and changes only the
interactive value:

```powershell
.\desktop-heap.ps1 -Apply
```

Schedule a VPS reboot for the change to take effect; this interrupts all
terminals and services. If MT5 fails to launch without event 243, inspect its
bridge provisioning error, Windows Application/System logs, free RAM/disk, and
the terminal slot clone/launch logs first rather than changing desktop heap.
See Microsoft's [desktop heap guidance](https://learn.microsoft.com/en-us/troubleshoot/windows-server/performance/desktop-heap-limitation-out-of-memory).

Check active accounts against running MT5 processes and recent EA heartbeats:

```powershell
Set-Location C:\skud\final
.\reconcile-terminals.ps1
```

The report is read-only and distinguishes missing processes from terminals that
are running but have not confirmed an EA heartbeat. To launch only missing
active accounts, use `.\reconcile-terminals.ps1 -RecoverMissing` and type
`LAUNCH` when prompted. The bridge re-checks processes immediately before
launching; it never stops running terminals. A launch request does not confirm
broker authorization, so rerun the report after MT5 has had time to connect.
Run the script as the same Windows user that starts the bridge so its DPAPI
protected key can be read.

## 6. Register the mentor and test a demo student

After the bridge health check succeeds, register the mentor through the
protected `POST /api/admin/mentors` route using `SKUD_MENTOR_SETUP_CODE`. The
Mentor EA uses the platform `SKUD_BRIDGE_KEY`; managed terminals receive it
automatically. For a manually managed terminal, enter the same key in the EA's
`BridgeKey` input. Compile the Mentor EA, set its `BridgeUrl` to
`https://skud.toporapula.dev`, attach it to a chart in the master terminal, and
save that chart profile as `Mentor`. The launcher prefers the
`Mentor` profile when it auto-discovers chart templates. Allow WebRequest to
`https://skud.toporapula.dev` in the master terminal's Expert Advisors options.
Managed terminals inherit that allowlist from the master before launch.

Enable demo enrollment only after mentor registration and the student EA/chart
template are ready. Submit a Deriv demo login, trading password, and server from
the website. The dashboard should show the actual
login/server and wait for a matching EA heartbeat before reporting connected.
Verify the test account and copied trades in MT5 before inviting anyone else.

`GET /v1/status?login=<login>` returns the latest confirmed balance and currency,
`state`, `terminal_connected`, `trading_allowed`, `margin_mode`, and
`copying_ready`. With the currently deployed legacy Student EA,
`copying_ready` is `null` because the EA does not report account mode; the bridge
must not claim a mode check passed or failed. An unconfirmed login includes a
prompt to check the login, trading password, and exact server. MT5 does not
provide the bridge a reliable broker rejection reason, so the bridge cannot
distinguish a wrong password from every other login/connection failure.

Copy trading requires a hedging account. Once MT5 reports netting or exchange
mode, new mentor opens are skipped with `skipped_unsupported_mode` in the
mentor-event response; previously queued mentor orders are failed rather than
delivered. The legacy Student EA does not report account mode, so this protection
cannot identify netting accounts until that information is available. Manual
orders and already-mapped close requests are unchanged.

Run bridge regression tests from this folder:

```powershell
python -m unittest discover -s . -p test_bridge.py -v
```

## 7. Mentor-hosted terminal (optional)

Instead of running the Mentor EA on the mentor's laptop, the bridge can host the
mentor's MT5 account in its own provisioned terminal slot. Register (or update)
the mentor with a trading password:

```powershell
Invoke-RestMethod -Method Post https://skud.toporapula.dev/v1/mentors `
  -Headers @{ Authorization = "Bearer $key" } -ContentType "application/json" `
  -Body (@{
    mentor_id = "mentor-skud-01"; mentor_name = "SkudTurbo";
    login = "987654"; server = "OtherBroker-Demo"; password = "<mt5 password>"
  } | ConvertTo-Json)
```

When `password` is present (empty or 6-128 characters) the bridge:

1. Claims a terminal slot (`SKUD_TERMINAL_MASTER` clone or a free slot, exactly
   like student provisioning) and upserts an `accounts` row with
   `role='mentor'` and `mentor_id` pointing at the mentor.
2. Installs the Mentor EA (`SKUD_MENTOR_EA_SOURCE`) and the mentor chart
   template (`SKUD_MENTOR_CHART_TEMPLATE`), rewriting `BridgeKey=`
   (`SKUD_BRIDGE_KEY`), `MentorId=`,
   and `MentorName=` inside the copied `.chr` (UTF-16 aware, same as the
   student `EaToken` rewrite).
3. Launches the terminal with `startup.ini` auto-login and returns a
   `terminal` field (`"launched"`, warnings, or `"failed: ..."`) in the JSON
   response.

The mentor then trades on that VPS terminal; the Mentor EA publishes events as
usual and never copies to its own account (fan-out skips the source login).

## 8. Copy scaling and account management

Every follower account carries a `volume_multiplier` (0.01-100, default 1) and
a `role` (`student`, default, or `mentor`). When a mentor open event fans out,
each follower's order volume is `event volume x multiplier`, then clamped and
step-rounded using the volume_min/volume_max/volume_step that follower's
terminal last reported for the symbol (via `POST /v1/prices`); with no report
the volume is clamped to [0.01, 100]. Keep multipliers conservative for small
accounts — copying is not balance-proportional, so a follower trading a much
smaller account than the mentor must use a low multiplier to avoid
mentor-sized lots.

Additional endpoints (all require the bridge key except where noted):

- `GET /v1/accounts` — every account now also returns `mentor_id`,
  `volume_multiplier`, and `role`.
- `POST /v1/accounts` — accepts optional `role` and `volume_multiplier`.
- `POST /v1/accounts/<login>/mentor` — body `{mentor_id, volume_multiplier?}`.
  Assigns the account to a mentor (404 on unknown account or mentor) or clears
  the assignment with `"mentor_id": ""`. `volume_multiplier` is updated only
  when provided.
- `GET /v1/mentors` — every mentor with an `active_followers` count, ordered by
  creation time.
- `GET /v1/mentors/<id>` — the mentor row (no `token_hash`), its follower list
  (`login`, `server`, `is_active`, `volume_multiplier`, `role`, plus terminal
  `connected`/`last_seen`/`balance`/`currency` via a LEFT JOIN on
  `terminal_status`), and the latest 50 `trade_events`.
- `GET /v1/status?login=<login>` — live login confirmation, last confirmed
  balance, account mode, and copy-readiness state for a registered account.
- `GET /v1/prices?login=<login>` — price rows filtered to one account (exact
  match, same row shape as the unfiltered list).

## Security and limitations

- MT5 passwords are stored in plaintext in `data\skud.sqlite3` and slot
  `startup.ini` files. This is demo-only until encryption at rest, user
  authentication, rate limiting, and access controls are implemented.
- The bridge response means a command was accepted, not that a broker executed
  it. Confirm fills and account state in MT5.
- Copy support currently covers market opens and full closes, with per-follower
  lot scaling (`volume_multiplier`, clamped to the broker's reported
  volume_min/max/step). Symbol mapping, pending order changes, partial closes,
  and SL/TP modifications are not implemented.
- Student EA symbol coverage (build 8.10) is the full Deriv forex/metals list —
  30 symbols from EURUSD through XAGUSD. Deriv synthetic indices are still
  excluded from copy trading.
- Do not share bridge keys, mentor tokens, or MT5 passwords.
