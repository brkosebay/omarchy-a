# Touch ID

On iPhones and iPads Touch ID sits behind the Secure Enclave (SEP), and Linux
shares it with iOS (iPadOS on an iPad; the texts name the device's own system,
called iOS below): the fingers are iOS's, Linux reads them again at every
boot, and Touch ID works only after the iOS passcode was entered once in that
boot, as iOS itself asks after a restart. Every passcode try counts against
iOS's own failed-passcode counter and back-off, so the desktop never retries by
itself.

Touch ID is the only fingerprint reader these devices have. The desktop part
is the same on every one of them; what differs per device is a **backend**,
named by a small descriptor (below). A device without a backend sees nothing
of this: Settings' Fingerprint row and upstream's fingerprint commands behave
as upstream's.

## What comes from upstream

| piece | upstream (Omarchy at the pin) | here |
|---|---|---|
| fprintd, `pam_fprintd` | fprintd and libfprint packages | reused; the backend's package brings its libfprint driver |
| PAM for sudo and polkit | `omarchy-setup-security-fingerprint`'s `setup_pam_config` | reused unchanged |
| lock screen PAM (`omarchy-lock-fingerprint`), resume hook, stop timeout | `omarchy-apply-lock` | reused; the resume files now ship (they were missing), the installer's PIN check is kept, `--fingerprint on\|off` |
| lock screen matching | the lock plugin's fprintd path | reused; held until the backend says `ready` |
| reader detection | `omarchy-hw-fingerprint` (USB, `/usr/share/omarchy-platform/fingerprint-readers`) | reused; a backend counts as a reader |
| setup and removal | terminal wizard, `enable-fingerprint` / `disable-fingerprint` lifecycle hooks (a Mac's Touch ID) | adapted: on a backend no wizard, no `libfprint-git`, no `fprintd-delete` |
| passcode step, hand-over, enrolment with the passcode, Settings page | none (a Mac's Touch ID is Linux's own; no shared keybag) | new: a phone or tablet shares Touch ID with iOS and has no keyboard |

The Mac's way (omarchy-mac's `fingerprint-readers` file naming a one-word
status file, and its lifecycle hooks asking for consent) does not fit: the
shared state is several values, consent and the iOS passcode are the
backend's, and enrolment needs the passcode, which fprintd cannot pass on.

## What the user sees

After a restart, as on iOS, there is one entry: the lock screen says that the
passcode is needed for Touch ID, and the PIN it accepts also turns Touch ID on
(the **hand-over**, on by default). Only when that cannot work does the
desktop ask for the iOS passcode itself, once, in a **passcode step** drawn
like the lock screen.

| state | lock screen (in place of the fingerprint hint) | passcode step | Settings, Touch ID |
|---|---|---|---|
| no backend | as upstream (fprintd decides) | never shown | upstream's setup |
| `off` | as upstream | never shown | "Off" |
| `preparing` | "Touch ID is starting." fprintd not asked | "Touch ID is starting…" | "Starting" |
| `needs-passcode`, hand-over on, no failed attempt | "Touch ID requires your passcode after a restart." | keypad, Use Letters, Turn On / Not Now | "Needs your iOS passcode", Turn On Touch ID |
| `needs-passcode` otherwise, `wrong-passcode` with `retries_allowed=1` | "Touch ID requires your iOS passcode after a restart." | the prompt, with the failed count | as above |
| `unlocking` | "Turning on Touch ID…" | no input | "Turning on" |
| `wrong-passcode`, `retries_allowed=0` | "Touch ID is off. Unlock with your passcode." | no input | "Off until a restart" |
| `backoff` | as above | "iOS asks you to wait m:ss…" | the wait |
| `failed` | as above | "…could not start. Restart to try again." and `detail` | reason |
| `ready` | unlock by finger, when fingerprint unlock is on | "Touch ID is on." | fingers, Add a Fingerprint |

1. **The usual case.** The PIN is checked by PAM as always (the installer's
   PIN check, or the account password). Only after PAM accepted it, and only
   at `needs-passcode` with no failed attempt, it goes to the unlock helper on
   stdin, once per boot. The unlock never waits for it: a notification says
   "Turning on Touch ID…" and is replaced by the result.
2. **The PIN is not the iOS passcode.** That one try counted. The hand-over
   turns itself off for good (`touchid-same-pin-off`), and the passcode step
   opens at once. It can be turned on again in Settings.
3. **Unlocked too early** (`preparing`), with the hand-over off, or not
   through the PIN: nothing is sent and nothing is kept. Once the state asks
   for the passcode, the step opens, once per boot. Opened by itself it takes
   no keys until tapped, so typing into another app cannot spend an attempt.

**Settings → Privacy & Security → Fingerprint** opens the Touch ID page: the
state, the fingers, failed attempts and why Touch ID stopped; **Turn On Touch
ID** and **Add a Fingerprint** (both open the lock's passcode step, so the
passcode is never typed into Settings); **Fingerprint Unlock** (lock screen,
sudo, polkit: its root part opens the fingerprint setup's terminal); and the
**Screen Lock PIN Is My iOS Passcode** switch (the hand-over).

**Adding a finger** (`ready`, a backend with an enrolment helper): the step
asks for the iOS passcode, then shows the touches and their progress, with
Cancel until the last touch. The finger is added in iOS too. Afterwards it
says to start iOS once before another change. A wrong passcode, a stop or a
cancel allows no second try in this boot. If writing iOS's files did not
finish, a critical notification says to restart Linux and unlock here once
before starting iOS. Fingers are removed in iOS (Settings, Touch ID &
Passcode).

**Removing fingerprint authentication** on a device with a backend only turns
fingerprint unlock off: no `fprintd-delete`, no removal of fprintd's store,
the packages or the reader. The terminal fingerprint setup (the menu's entry)
offers the same as the page, for a keyboard.

## The backend interface

### Descriptor

One file per backend in `/usr/lib/omarchy-a/touchid/NAME.conf`, `key=value`,
`#` comments; only absolute paths are taken and nothing is run as code:

| key | meaning |
|---|---|
| `present` | a device node or file that exists where the backend is (its reader) |
| `state` | the state file (below); the backend also counts when it exists |
| `unlock` | root helper: iOS passcode on stdin, turns Touch ID on for this boot |
| `enrol` | optional root helper: adds a finger with the passcode on stdin |
| `system` | optional: the system's name in texts; else iPadOS when the device tree model says iPad, iOS otherwise |

`omarchy-touchid-backend [KEY]` prints the first present backend (name order)
and exits 0, or exits 1 without one. This package ships `sep-a9.conf` for the
`sep-a9` SEP service of the A9 (iPad 5); the A10 (iPhone 7) port uses the
same SEP and Touch ID drivers and reader and is expected to take it once that
service runs there. It moves to the service's package once that ships one.

### State file

The backend writes it, mode 0644, replaced atomically, no secrets:

```
state=off|preparing|needs-passcode|unlocking|ready|wrong-passcode|backoff|failed
detail=<text>
failed_attempts=N
backoff_seconds=N
retries_allowed=0|1
fingers=N
```

A missing file is `off`. An unknown `state` is shared mode in an unknown
state: nothing is offered. Numbers that are not 1–6 digits read as 0;
`detail` is cut to printable ASCII, 160 characters. Just before `ready` the
backend writes fprintd's store, so `fprintd-list` and `pam_fprintd` see the
fingers; before `ready` fprintd lists none. `omarchy-touchid-state [KEY]`
prints it checked (exit 0 in shared mode).

The shell watches it with a `FileView`; transitional states, an open step, an
attempt in flight and a missing file on a device with a backend are also
re-read every 5 s.

### Unlock helper

`omarchy-touchid-unlock [--handover]` runs `pkexec UNLOCK` as a child with
its own stdin: the passcode, **without** a trailing newline, then EOF. Exit
codes: 0 ready, 7 wrong passcode, 4 stopped, 5 not shared (no consent); the
wrapper's own, with nothing sent: 3 no backend, 75 another Touch ID call
runs, 76 the state is not waiting for the passcode, 77 hand-over off. The
helper's last stdout line is `RESULT state=… failed_attempts=N
backoff_seconds=N`. `--handover` writes the off flag before the helper starts
and removes it only for 0, 5, 126 and 127, so a PIN that is not the passcode
costs one attempt, ever.

### Enrolment helper

`omarchy-touchid-enrol [--name NAME]` runs `pkexec ENROL [--name NAME]` at
`ready` only. Stdin: the passcode and a newline, then optionally `cancel` and
a newline, honoured until the last touch (keep stdin open; EOF cancels
nothing). Stdout, one line per event:

```
ENROL phase=checking|passcode|touch|saving|writing|confirming|done
ENROL touch=N of=M percent=P guidance=place|lift|hold|none taken=0|1
RESULT enrol=<result> uuid=<32 hex or -> fingers=N again=now|reboot|ipados detail=<text>
```

| `enrol=` | exit | meaning |
|---|---|---|
| `done` | 0 | added here and in iOS; start iOS once before the next change |
| `refused` | 4 | nothing sent or written; `detail` says why |
| `not-shared` | 5 | not a shared device |
| `wrong-passcode` | 7 | no token for the passcode; no second try in this boot |
| `stopped` | 4 | failed after it began; iOS's files unchanged; restart |
| `cancelled` | 9 | as `stopped`, after `cancel` |
| `unfinished` | 8 | the write of iOS's files did not finish: restart Linux and unlock here before starting iOS |

The wrapper's own, with nothing sent: 3 no enrolment helper, 75 busy, 76 not
`ready` (each with a `RESULT enrol=refused` or `busy` line).

### Authorisation

Both helpers are started only through the wrappers, with `pkexec`. The
backend's package ships a polkit action for exactly each helper path
(`allow_active=yes`): the active local session needs no password and no
agent, because the passcode is the authentication. An inactive or SSH
session is refused, so the shell must run inside the graphical session.
The fingerprint verify of `pam_fprintd` needs fprintd's
`net.reactivated.fprint.device.verify`, which is `allow_active` too.

The passcode never goes to argv, the environment, a log, a file or the
clipboard: the step keeps it in QML memory until the helper starts, the lock
screen passes the PIN it already holds for PAM, and the terminal fallback uses
`read -rs` and a builtin `printf` into a pipe. IPC (`omarchy-shell touchid
open|enrol|status`) only opens the step; it takes no arguments.

### Per-boot and per-user files

- `$XDG_RUNTIME_DIR/omarchy/touchid-offered`, `touchid-pin-forwarded`,
  `touchid-enrol-blocked`;
- `$XDG_RUNTIME_DIR/omarchy-touchid.lock` (one Touch ID call at a time);
- `~/.local/state/omarchy/toggles/touchid-same-pin-off` (hand-over off; an
  earlier opt-in flag `touchid-same-pin` still means on).

## A new backend

A device with Touch ID adds a descriptor and provides:

1. a state file with the contract above, written at every boot (`off` where
   Touch ID is not shared);
2. an unlock helper with the stdin, exit code and `RESULT` contract above,
   and a polkit action for its path;
3. optionally an enrolment helper with the contract above;
4. a libfprint driver whose prints fprintd matches once `ready`, and
   fprintd's store written before `ready`.

Nothing in the desktop names a board, chip or helper path.

## Files

- `desktop/shell/bin/omarchy-touchid-backend`, `omarchy-touchid-state`,
  `omarchy-touchid-unlock`, `omarchy-touchid-enrol`,
  `omarchy-toggle-touchid-same-pin`;
  `system/overlay/usr/lib/omarchy-a/touchid/sep-a9.conf`.
- `desktop/shell/shell/plugins/lock/TouchIdModel.js` (state machine, enrol
  lines) and `TouchId.qml` (state watch, passcode step, hand-over,
  enrolment, notifications, IPC target `touchid`). They are part of the lock
  plugin on purpose: the shell does not publish authentication services to
  other plugins, which keeps the passcode and the calls that spend an iOS
  attempt out of their reach.
- `desktop/shell/shell/plugins/lock/Service.qml`, `FingerprintModel.js`,
  `LockView.qml`: no fprintd before `ready`, the finger offered from the
  state file, the hand-over in PAM's success branch, the notice.
- `desktop/shell/shell/settings/TouchIdPage.qml` and the Fingerprint row.
- `desktop/shell/bin/omarchy-hw-fingerprint`,
  `omarchy-setup-security-fingerprint`, `omarchy-remove-security-fingerprint`,
  `omarchy-apply-lock`: upstream's at the pin, carried unchanged in one commit
  and changed in later ones, so `git diff` of that commit shows the whole
  change against upstream.
- `desktop/install-tree` ships upstream's `fprintd-resume` sleep hook and
  `fprintd.service.d/10-stop-timeout.conf`, which `omarchy-apply-lock`
  installs when it turns on fingerprint unlock.

## Testing

```
python3 -m unittest tests.test_touchid
```

The tests use a fake descriptor (`OMARCHY_TOUCHID_BACKENDS`, ignored as root)
and state file, a fake `pkexec` on `PATH` that records argv, environment and
stdin, and fake `sudo`, `fprintd-*` and `pacman` that only record calls. The
model tests need `node`; the real-lock test needs `flock`.

By hand, with the shell started with `OMARCHY_TOUCHID_BACKENDS` pointing at a
directory whose descriptor names a fake state file:

```
omarchy-shell touchid open
omarchy-shell touchid enrol
omarchy-shell touchid status
```

A fake state file does not fake the helpers: "Turn On", "Add" and an unlock
while the fake says `needs-passcode` with the hand-over on still run the
descriptor's helpers through `pkexec`, and on a shared device that spends a
real iOS attempt. Point `unlock=` and `enrol=` at harmless programs, turn the
hand-over off first (`omarchy-toggle-touchid-same-pin off`), or put a fake
`pkexec` first on the shell's `PATH`.

## Not verified without a device

- The QML of the enrol mode and the Settings page has not run on a screen
  (no Quickshell or qmllint on the build host); the model, the scripts and
  source-level rules are tested.
- The enrolment helper against a real enrolment, the cancel, and the
  unfinished-write notification.
- Suspend, resume, then a finger in shared mode.
