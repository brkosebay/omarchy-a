"""Touch ID shared with iOS: the backend lookup, the passcode step's state
machine, the same-PIN handover only after PAM success, adding a finger, the
shared-mode fingerprint settings and Settings page, and no passcode in argv or
the environment. Runs against a fake backend descriptor and state file and a
fake pkexec/helper; nothing here talks to a Secure Enclave."""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

PROJECT = Path(__file__).resolve().parents[1]
BIN = PROJECT / 'desktop/shell/bin'
PLUGINS = PROJECT / 'desktop/shell/shell/plugins'
MODEL = PLUGINS / 'lock/TouchIdModel.js'
FINGERPRINT_MODEL = PLUGINS / 'lock/FingerprintModel.js'
LOCK = PLUGINS / 'lock/Service.qml'
LOCKVIEW = PLUGINS / 'lock/LockView.qml'
STRINGS = PROJECT / 'desktop/shell/default/i18n/en/shell.json'
TOUCHID = PLUGINS / 'lock/TouchId.qml'
PAGE = PROJECT / 'desktop/shell/shell/settings/TouchIdPage.qml'
DESCRIPTOR = PROJECT / 'system/overlay/usr/lib/omarchy-a/touchid/sep-a9.conf'
SECRET = 'S3cr3t-pass 42'

STATES = {
    'off': 'state=off\n',
    'preparing': 'state=preparing\ndetail=sep booting\nfailed_attempts=0\nbackoff_seconds=0\nretries_allowed=0\nfingers=0\n',
    'needs': 'state=needs-passcode\ndetail=\nfailed_attempts=0\nbackoff_seconds=0\nretries_allowed=1\nfingers=0\n',
    'wrong-retry': 'state=wrong-passcode\nfailed_attempts=2\nbackoff_seconds=0\nretries_allowed=1\nfingers=0\n',
    'wrong-final': 'state=wrong-passcode\nfailed_attempts=3\nretries_allowed=0\n',
    'backoff': 'state=backoff\nfailed_attempts=6\nbackoff_seconds=60\nretries_allowed=0\n',
    'failed': 'state=failed\ndetail=keybag load refused\n',
    'ready': 'state=ready\ndetail=\nfailed_attempts=0\nbackoff_seconds=0\nretries_allowed=0\nfingers=3\n',
}


def write_exe(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@unittest.skipUnless(shutil.which('node'), 'node is required for the Touch ID model')
class TouchIdModelTests(unittest.TestCase):
    def run_node(self, body):
        script = r'''
const assert = require('node:assert/strict');
const M = require(process.argv[1]);
const F = require(process.argv[2]);
const S = JSON.parse(process.argv[3]);
''' + body
        strings = {k: v for k, v in json.loads(STRINGS.read_text()).items() if k.startswith('touchid.')}
        script = script.replace("const S = JSON.parse(process.argv[3]);",
                                "const S = JSON.parse(process.argv[3]);\nconst T = JSON.parse(process.argv[4]);")
        result = subprocess.run(['node', '-e', script, str(MODEL), str(FINGERPRINT_MODEL), json.dumps(STATES),
                                 json.dumps(strings)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_missing_file_is_off_and_garbage_offers_nothing(self):
        self.run_node(r'''
assert.equal(M.view(M.parse(null)), 'hidden');
assert.equal(M.view(M.parse(S.off)), 'hidden');
assert.equal(M.view(M.parse('')), 'unknown');
assert.equal(M.view(M.parse('state=bogus\n')), 'unknown');
const s = M.parse('state=needs-passcode\nfailed_attempts=-1\nbackoff_seconds=9x\nfingers=1e3\ndetail=a\u0007b\n');
assert.equal(s.failedAttempts, 0); assert.equal(s.backoffSeconds, 0); assert.equal(s.fingers, 0);
assert.equal(s.detail, 'ab');
''')

    def test_each_state_maps_to_one_view(self):
        self.run_node(r'''
const v = k => M.view(M.parse(S[k]));
assert.equal(v('preparing'), 'starting');
assert.equal(v('needs'), 'prompt');
assert.equal(v('wrong-retry'), 'prompt');
assert.equal(v('wrong-final'), 'noRetry');
assert.equal(v('backoff'), 'backoff');
assert.equal(v('failed'), 'failed');
assert.equal(v('ready'), 'ready');
assert.equal(M.parse(S.ready).fingers, 3);
assert.equal(M.parse(S.failed).detail, 'keybag load refused');
''')

    def test_submit_only_from_the_prompt_and_one_at_a_time(self):
        self.run_node(r'''
const p = k => M.parse(S[k]);
assert.ok(M.canSubmit(p('needs'), false, '1234'));
assert.ok(!M.canSubmit(p('needs'), true, '1234'));
assert.ok(!M.canSubmit(p('needs'), false, ''));
for (const k of ['preparing', 'wrong-final', 'backoff', 'failed', 'ready', 'off'])
  assert.ok(!M.canSubmit(p(k), false, '1234'), k);
assert.ok(M.transitional(p('preparing')) && M.transitional(p('backoff')));
assert.ok(!M.transitional(p('needs')) && !M.transitional(p('ready')));
''')

    def test_the_sheet_is_offered_once_after_unlock(self):
        self.run_node(r'''
const p = k => M.parse(S[k]);
assert.ok(M.shouldOfferAfterUnlock(p('needs'), false));
assert.ok(!M.shouldOfferAfterUnlock(p('needs'), true));
assert.ok(!M.shouldOfferAfterUnlock(p('preparing'), false));
assert.ok(!M.shouldOfferAfterUnlock(p('ready'), false));
assert.ok(!M.shouldOfferAfterUnlock(p('off'), false));
''')

    def test_the_same_pin_goes_only_after_pam_success_and_never_twice(self):
        self.run_node(r'''
const p = k => M.parse(S[k]);
const base = { optIn: true, pamSucceeded: true, state: p('needs'), alreadyForwarded: false, inFlight: false, secret: '123456' };
assert.ok(M.shouldForwardPin(base));
assert.ok(!M.shouldForwardPin({ ...base, pamSucceeded: false }), 'PAM rejected');
assert.ok(!M.shouldForwardPin({ ...base, pamSucceeded: undefined }), 'PAM unknown');
assert.ok(!M.shouldForwardPin({ ...base, optIn: false }), 'default off');
assert.ok(!M.shouldForwardPin({ ...base, alreadyForwarded: true }), 'once per boot');
assert.ok(!M.shouldForwardPin({ ...base, inFlight: true }));
assert.ok(!M.shouldForwardPin({ ...base, secret: '' }));
for (const k of ['wrong-retry', 'wrong-final', 'backoff', 'preparing', 'ready', 'failed', 'off'])
  assert.ok(!M.shouldForwardPin({ ...base, state: p(k) }), k);
assert.ok(!M.shouldForwardPin({ ...base, state: M.parse('state=needs-passcode\nfailed_attempts=1\n') }),
          'a failed attempt means the PIN is not the passcode');
assert.ok(!M.shouldForwardPin(undefined));
''')

    def test_helper_results_and_exit_codes(self):
        self.run_node(r'''
const r = M.parseResult('working\nRESULT state=wrong-passcode failed_attempts=2 backoff_seconds=0\n');
assert.deepEqual(r, { state: 'wrong-passcode', failedAttempts: 2, backoffSeconds: 0 });
assert.equal(M.parseResult('no result here'), null);
assert.equal(M.parseResult('RESULT state=evil failed_attempts=x').state, 'unknown');
assert.equal(M.exitOutcome(0), 'ready');
assert.equal(M.exitOutcome(7), 'wrong');
assert.equal(M.exitOutcome(4), 'stopped');
assert.equal(M.exitOutcome(5), 'noConsent');
assert.equal(M.exitOutcome(75), 'busy');
assert.equal(M.exitOutcome(76), 'notWaiting');
assert.equal(M.exitOutcome(1), 'error');
''')

    def test_backoff_counts_down_and_keypad_takes_digits_only(self):
        self.run_node(r'''
const s = M.parse(S.backoff);
assert.equal(M.backoffRemaining(s, 1000, 1000), 60);
assert.equal(M.backoffRemaining(s, 1000, 31500), 30);
assert.equal(M.backoffRemaining(s, 1000, 999999), 0);
assert.equal(M.formatDuration(61), '1:01');
assert.equal(M.formatDuration(3661), '1:01:01');
assert.equal(M.keypadAppend('12', '3'), '123');
assert.equal(M.keypadAppend('12', 'a'), '12');
assert.equal(M.keypadAppend('1234567890123456', '7'), '1234567890123456');
''')

    def test_the_hand_over_is_on_by_default(self):
        self.run_node(r'''
assert.equal(M.handoverEnabled(false), true);
assert.equal(M.handoverEnabled(undefined), true, 'no off flag read yet: on');
assert.equal(M.handoverEnabled(true), false);
const base = { optIn: M.handoverEnabled(false), pamSucceeded: true, state: M.parse(S.needs),
               alreadyForwarded: false, inFlight: false, secret: '123456' };
assert.ok(M.shouldForwardPin(base));
assert.ok(!M.shouldForwardPin({ ...base, optIn: M.handoverEnabled(true) }));
''')

    def test_a_wrong_hand_over_turns_it_off_and_asks_in_the_step(self):
        self.run_node(r'''
const wrong = M.handoverFollowUp(M.exitOutcome(7));
assert.equal(wrong.disableHandover, true);
assert.equal(wrong.openStep, true);
assert.equal(wrong.message, 'touchid.pinNotPasscode');
const ready = M.handoverFollowUp(M.exitOutcome(0));
assert.equal(ready.disableHandover, false); assert.equal(ready.openStep, false);
assert.equal(ready.notify, 'touchid.notifyOn'); assert.equal(ready.offered, true);
for (const code of [75, 76]) {
  const f = M.handoverFollowUp(M.exitOutcome(code));
  assert.ok(!f.disableHandover && !f.openStep && !f.offered, String(code));
}
for (const code of [4, 1, 126, 127]) {
  const f = M.handoverFollowUp(M.exitOutcome(code));
  assert.equal(f.notify, 'failed', String(code));
  assert.ok(!f.openStep, String(code));
  assert.equal(f.offered, false, 'the step can still be offered later');
  // As omarchy-touchid-unlock --handover does: off unless pkexec refused.
  assert.equal(f.disableHandover, code !== 126 && code !== 127, String(code));
}
const off = M.handoverFollowUp(M.exitOutcome(77));
assert.ok(off.disableHandover && !off.openStep && !off.offered);
assert.equal(off.notify, 'touchid.notifyNeedsPasscode');
// After it, the PIN is never sent again, whatever the state says.
const s = M.parse(S.needs);
assert.ok(!M.shouldForwardPin({ optIn: M.handoverEnabled(true), pamSucceeded: true, state: s,
                                alreadyForwarded: false, inFlight: false, secret: '123456' }));
for (const k of [wrong.message, wrong.notify, ready.notify]) assert.ok(k in T, k);
''')

    def test_an_unlock_before_touch_id_waits_keeps_nothing_and_asks_once_later(self):
        self.run_node(r'''
// The boot: unlocked while the SEP is still starting.
let offered = false, forwarded = false;
const pin = '123456';
const early = M.parse(S.preparing);
assert.ok(!M.shouldForwardPin({ optIn: true, pamSucceeded: true, state: early, alreadyForwarded: forwarded,
                                inFlight: false, secret: pin }), 'nothing is sent while preparing');
assert.ok(!M.shouldOfferAfterUnlock(early, offered), 'and nothing is asked yet');
assert.equal(M.lockNotice(early, true, false), 'touchid.lockStarting');
// Later the service asks for the passcode: the step is offered, once.
const later = M.parse(S.needs);
assert.ok(M.shouldOfferAfterUnlock(later, offered));
offered = true;
assert.ok(!M.shouldOfferAfterUnlock(later, offered));
// The same while an attempt runs.
assert.ok(!M.shouldForwardPin({ optIn: true, pamSucceeded: true, state: M.parse('state=unlocking\n'),
                                alreadyForwarded: false, inFlight: false, secret: pin }));
''')

    def test_the_lock_screen_says_what_the_passcode_does(self):
        self.run_node(r'''
const n = (k, on, fwd) => M.lockNotice(M.parse(S[k]), on, fwd);
assert.equal(M.lockNotice(M.parse(null), true, false), '', 'not shared: nothing changes');
assert.equal(n('ready', true, true), '');
assert.equal(n('needs', true, false), 'touchid.lockNeedsPasscode');
assert.equal(n('needs', false, false), 'touchid.lockNeedsSystemPasscode', 'hand-over off: asked after unlock');
assert.equal(n('needs', true, true), 'touchid.lockNeedsSystemPasscode', 'already handed over in this boot');
assert.equal(n('wrong-retry', true, false), 'touchid.lockNeedsSystemPasscode');
assert.equal(n('preparing', true, false), 'touchid.lockStarting');
assert.equal(M.lockNotice(M.parse('state=unlocking\n'), true, true), 'touchid.unlocking');
for (const k of ['wrong-final', 'backoff', 'failed']) assert.equal(n(k, true, false), 'touchid.lockOff', k);
assert.equal(M.lockNotice(M.parse('state=bogus\n'), true, false), 'touchid.lockOff');
assert.equal(M.lockNotice(M.parse(S.needs), true, false).length > 0, true);
for (const k of ['touchid.lockStarting', 'touchid.lockNeedsPasscode', 'touchid.lockNeedsSystemPasscode',
                 'touchid.lockOff', 'touchid.unlocking', 'touchid.notifyFailed', 'touchid.noConsent'])
  assert.ok(k in T, k);
assert.ok(!/\biPad\b/.test(T['touchid.lockNeedsPasscode'] + T['touchid.lockNeedsSystemPasscode']),
          'capability wording, no device name');
''')

    def test_shared_mode_offers_the_finger_from_the_state_file(self):
        self.run_node(r'''
assert.equal(M.sharedFingerprintProbe(M.parse(S.ready), true), 'yes');
assert.equal(M.sharedFingerprintProbe(M.parse(S.ready), false), 'no', 'fingerprint unlock is off');
assert.equal(M.sharedFingerprintProbe(M.parse('state=ready\nfingers=0\n'), true), 'no', 'no finger in iPadOS');
for (const k of ['needs', 'preparing', 'failed']) assert.equal(M.sharedFingerprintProbe(M.parse(S[k]), true), 'no', k);
''')

    def test_the_lock_tries_fingerprints_only_off_shared_mode_or_when_ready(self):
        self.run_node(r'''
assert.ok(F.sharedModeAllows('hidden'));
assert.ok(F.sharedModeAllows('ready'));
for (const v of ['starting', 'prompt', 'unlocking', 'backoff', 'noRetry', 'failed', 'unknown'])
  assert.ok(!F.sharedModeAllows(v), v);
''')


class TouchIdSourceTests(unittest.TestCase):
    """What a QML test harness cannot run here, checked in the source."""

    def password_on_completed(self, text):
        block = text[text.index('id: passwordPam'):]
        block = block[block.index('onCompleted: function(result) {'):]
        return block[:block.index('onError:')]

    def test_the_pin_is_forwarded_only_in_the_password_pam_success_branch(self):
        text = LOCK.read_text()
        calls = [m.start() for m in re.finditer(r'root\.forwardPinToTouchId\(', text)]
        self.assertEqual(len(calls), 1, 'exactly one call site')
        handler = self.password_on_completed(text)
        self.assertIn('root.forwardPinToTouchId(accepted)', handler)
        success = handler[handler.index('if (result === PamResult.Success) {'):handler.index('} else {')]
        self.assertIn('root.forwardPinToTouchId(accepted)', success)
        failure = handler[handler.index('} else {'):]
        self.assertNotIn('forwardPinToTouchId', failure)
        fingerprint = text[text.index('id: fingerprintPam'):]
        fingerprint = fingerprint[:fingerprint.index('\n  }\n')]
        self.assertNotIn('forwardPinToTouchId', fingerprint)

    def test_the_lock_gates_fingerprint_on_the_shared_state(self):
        text = LOCK.read_text()
        self.assertIn('if (!fingerprintAllowed) return', text)
        refresh = text[text.index('function refreshFingerprintStatus()'):]
        refresh = refresh[:refresh.index('\n  }\n')]
        self.assertIn('applyFingerprintProbe("no")', refresh)

    def test_the_lock_screen_shows_the_notice_in_keypad_mode_and_behind_failures(self):
        view = LOCKVIEW.read_text()
        line = view[view.index('id: failureLine'):]
        line = line[:line.index('\n        }\n')]
        notice = re.search(r'readonly property bool notice: (.*)', line).group(1)
        self.assertNotIn('touchPin', notice, 'the iPad runs the keypad (touchPin) lock')
        self.assertIn('!root.errorState', notice)
        self.assertIn('Commons.Color.lock.text', line)
        lock = LOCK.read_text()
        self.assertIn('noticeText: touchId.lockNoticeKey.length > 0 ? touchId.t(touchId.lockNoticeKey) : ""', lock)

    def test_shared_mode_does_not_ask_fprintd_for_the_lock_screen(self):
        lock = LOCK.read_text()
        refresh = lock[lock.index('function refreshFingerprintStatus()'):]
        refresh = refresh[:refresh.index('\n  }\n')]
        shared = refresh[refresh.index('if (touchId.sharedMode) {'):]
        shared = shared[:shared.index('return')]
        self.assertNotIn('fingerprintCheckProc', shared)
        # Off shared mode the lock reads its fingerprint PAM file first and
        # asks fprintd only once that file loaded.
        self.assertLess(refresh.index('if (touchId.sharedMode)'), refresh.index('fingerprintConfig.reload()'))
        proc = lock[lock.index('id: sharedFingerprintCheckProc'):]
        proc = proc[:proc.index('\n  }\n')]
        self.assertNotIn('fprintd', proc.replace('/etc/pam.d/omarchy-lock-fingerprint', ''))
        self.assertIn('touchId.fingerprintStatus(exitCode === 0)', proc)

    def test_only_the_hand_over_runs_the_wrapper_with_handover(self):
        text = TOUCHID.read_text()
        self.assertIn('command: ["omarchy-touchid-unlock"]', text)
        self.assertEqual(text.count('"--handover"'), 1)
        start = text[text.index('function startAttempt('):text.index('function finishAttempt(')]
        self.assertIn('unlockProc.command = handoverAttempt ? ["omarchy-touchid-unlock", "--handover"] : ["omarchy-touchid-unlock"]', start)
        forward = text[text.index('function forwardScreenPin('):text.index('function submitFromSheet(')]
        self.assertIn('handoverAttempt = true', forward)
        self.assertIn('optIn: handoverOn', forward)
        submit = text[text.index('function submitFromSheet('):text.index('function startAttempt(')]
        self.assertIn('handoverAttempt = false', submit)
        self.assertNotIn('offered = true', forward, 'an unsent or refused hand-over still gets the step later')

    def test_a_step_that_opened_by_itself_takes_no_keys_until_tapped(self):
        text = TOUCHID.read_text()
        self.assertIn('WlrLayershell.keyboardFocus: root.armed ? WlrKeyboardFocus.Exclusive : WlrKeyboardFocus.None', text)
        catcher = text[text.index('id: keyCatcher'):]
        catcher = catcher[catcher.index('Keys.onPressed'):]
        self.assertTrue(catcher.split('\n')[1].strip() == 'if (!root.armed) return')
        submit = text[text.index('function submitFromSheet('):text.index('function startAttempt(')]
        self.assertIn('if (!armed ||', submit)
        offer = text[text.index('function maybeOffer('):text.index('function forwardScreenPin(')]
        self.assertIn('open()', offer)
        self.assertNotIn('open(true)', offer)
        ipc = text[text.index('ShellIpc {'):]
        self.assertIn('root.open(true)', ipc)
        self.assertIn('readOnly: root.inFlight || !root.armed', text)

    def test_notifications_never_carry_the_passcode(self):
        text = TOUCHID.read_text()
        for call in re.findall(r'notify\(([^\n]*)\)', text):
            self.assertNotRegex(call, r'(Secret|secret|keypadText|lettersInput)')
        notify = text[text.index('function notify('):text.index('function statusLine(')]
        self.assertIn('"notify-send", "-p"', notify)
        self.assertIn('"-r", notificationId', notify)

    def test_the_passcode_reaches_the_helper_on_stdin_only(self):
        text = TOUCHID.read_text()
        # One write per helper: the unlock closes stdin after it, the
        # enrolment keeps it open for "cancel".
        self.assertEqual(text.count('write(root.pendingSecret)'), 2)
        unlock = text[text.index('id: unlockProc'):]
        started = unlock[unlock.index('onStarted: {'):]
        started = started[:started.index('}')]
        self.assertIn('write(root.pendingSecret)', started)
        self.assertIn('stdinEnabled = false', started)
        enrol = text[text.index('id: enrolProc'):]
        started = enrol[enrol.index('onStarted: {'):]
        started = started[:started.index('}')]
        self.assertIn('write(root.pendingSecret)', started)
        self.assertIn('root.pendingSecret = ""', started)
        self.assertIn('enrolProc.write("cancel\\n")', text)
        self.assertNotRegex(text, r'console\.\w+\([^)]*(Secret|secret|keypadText|lettersInput)')
        self.assertNotRegex(text, r'execDetached\([^)]*(Secret|secret|keypadText|lettersInput)')
        self.assertNotIn('environment:', text)
        ipc = text[text.index('ShellIpc {'):]
        for signature in re.findall(r'function (\w+)\(([^)]*)\)', ipc):
            self.assertEqual(signature[1], '', f'IPC {signature[0]} takes no argument')

    def test_attempts_start_only_from_a_submit_or_the_pin_handover(self):
        text = TOUCHID.read_text()
        self.assertEqual(text.count('startAttempt('), 3, 'definition plus two callers')
        self.assertIn('function submitFromSheet()', text)
        self.assertIn('function forwardScreenPin(secret)', text)
        self.assertNotIn('Timer', text[text.index('function startAttempt'):text.index('function finishAttempt')])

    def test_touch_id_lives_inside_the_unpublished_lock_service(self):
        # The shell keeps authentication services (the lock) out of the
        # services other plugins can reach, so the passcode stays there too.
        self.assertFalse((PLUGINS / 'touchid').exists())
        manifest = json.loads((PLUGINS / 'lock/manifest.json').read_text())
        self.assertIn('authentication', manifest['omarchy']['capabilities'])
        lock = LOCK.read_text()
        self.assertIn('TouchId {', lock)
        self.assertIn('screenLocked: root.locked', lock)
        self.assertNotIn('firstPartyServiceFor("omarchy.touchid")', lock)
        self.assertIn('touchId.reread()', lock[lock.index('function beginLock()'):])
        self.assertIn('onScreenLockedChanged: maybeOffer()', TOUCHID.read_text())

    def test_a_failed_attempt_keeps_its_message(self):
        # open() clears the message, so it comes first.
        text = TOUCHID.read_text()
        step = text[text.index('function showStepResult('):text.index('function notify(')]
        self.assertLess(step.index('open()'), step.index('resultMessage = root.t("touchid.wrongPasscode")'))
        handover = text[text.index('function finishHandover('):text.index('function showStepResult(')]
        self.assertLess(handover.index('open()'), handover.index('resultMessage = root.t(follow.message)'))

    def test_new_strings_exist(self):
        strings = json.loads((PROJECT / 'desktop/shell/default/i18n/en/shell.json').read_text())
        used = set(re.findall(r'\.t\("((?:touchid|settings)\.[A-Za-z]+)"\)', TOUCHID.read_text() + PAGE.read_text()))
        used |= set(re.findall(r'"(touchid\.[A-Za-z]+)"', MODEL.read_text()))
        self.assertTrue(used)
        self.assertEqual(used - set(strings), set())
        # The device's own system is named by the backend, never written in.
        self.assertIn('%1', strings['touchid.sharedAttempts'])
        texts = ' '.join(v for k, v in strings.items() if k.startswith(('touchid.', 'settings.touchId')))
        self.assertNotRegex(texts, r'\biPad(OS)?\b')


@unittest.skipIf(os.geteuid() == 0, 'as root the scripts drop the fakes from PATH and write the real /etc/pam.d')
class TouchIdScriptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.runtime = self.root / 'run'
        self.runtime.mkdir(mode=0o700)
        self.fakes = self.root / 'fakes'
        self.fakes.mkdir()
        self.log = self.root / 'calls.log'
        self.log.touch()
        self.state = self.root / 'shared-state'
        # A backend as the A9's descriptor names it, with its state file here:
        # present once the state file exists.
        self.backends = self.root / 'backends'
        self.backends.mkdir()
        (self.backends / 'sep-a9.conf').write_text(
            f'state={self.state}\nunlock=/usr/bin/sep-a9-unlock\nenrol=/usr/bin/sep-a9-enrol\nsystem=iPadOS\n')
        self.usb = self.root / 'usb'
        self.usb.mkdir()
        # Anything privileged or fprintd-related only records that it was asked.
        for name in ('sudo', 'pacman', 'fprintd-enroll', 'fprintd-delete', 'fprintd-verify', 'fprintd-list',
                     'systemctl', 'omarchy-pkg-drop', 'omarchy-shell', 'busctl', 'omarchy-lifecycle-dispatch'):
            write_exe(self.fakes / name, f'#!/bin/bash\nprintf "%s\\n" "{name} $*" >> "{self.log}"\n'
                      '[[ $1 == tee ]] && cat >/dev/null\nexit 0\n' if name == 'sudo' else
                      f'#!/bin/bash\nprintf "%s\\n" "{name} $*" >> "{self.log}"\nexit 1\n')
        self.env = {
            'HOME': str(self.home), 'XDG_RUNTIME_DIR': str(self.runtime), 'USER': 'tablet',
            'PATH': f'{self.fakes}:{BIN}:{os.environ["PATH"]}', 'OMARCHY_TOUCHID_BACKENDS': str(self.backends),
            'OMARCHY_USB_DEVICES_PATH': str(self.usb), 'OMARCHY_PATH': str(PROJECT / 'desktop/shell'),
        }

    def set_state(self, key):
        self.state.write_text(STATES[key])

    def run_bin(self, name, *args, stdin=None, **env):
        return subprocess.run(['bash', str(BIN / name), *args], env={**self.env, **env}, input=stdin,
                              capture_output=True, text=True, timeout=20)

    def calls(self):
        return self.log.read_text()

    # omarchy-touchid-state

    def test_state_reads_the_fake_file_and_absence_means_off(self):
        result = self.run_bin('omarchy-touchid-state')
        self.assertEqual(result.returncode, 1)
        self.assertIn('state=off', result.stdout)
        self.set_state('ready')
        result = self.run_bin('omarchy-touchid-state')
        self.assertEqual(result.returncode, 0)
        self.assertIn('fingers=3', result.stdout)
        self.assertEqual(self.run_bin('omarchy-touchid-state', 'state').stdout, 'ready\n')
        self.state.write_text('state=nonsense\nfailed_attempts=abc\n')
        self.assertEqual(self.run_bin('omarchy-touchid-state', 'state').stdout, 'unknown\n')
        self.assertEqual(self.run_bin('omarchy-touchid-state', 'failed_attempts').stdout, '0\n')
        self.set_state('off')
        self.assertEqual(self.run_bin('omarchy-touchid-state').returncode, 1)
        self.assertEqual(self.run_bin('omarchy-touchid-state', 'bogus').returncode, 2)

    # omarchy-touchid-unlock

    def fake_unlock_chain(self, helper_exit):
        """A fake pkexec that records argv, environment and stdin, then a fake helper result."""
        self.capture = self.root / 'capture'
        self.capture.mkdir()
        self.set_state('needs')
        write_exe(self.fakes / 'flock', '#!/bin/bash\n[[ -n ${FAKE_FLOCK_BUSY:-} ]] && exit 1\nexit 0\n')
        write_exe(self.fakes / 'pkexec', f'''#!/bin/bash
printf '%s\\0' "$0" "$@" > "{self.capture}/argv"
env -0 > "{self.capture}/env"
cat > "{self.capture}/stdin"
echo "RESULT state=wrong-passcode failed_attempts=1 backoff_seconds=0"
exit {helper_exit}
''')

    def test_unlock_hands_the_passcode_on_stdin_only(self):
        self.fake_unlock_chain(7)
        result = self.run_bin('omarchy-touchid-unlock', stdin=SECRET)
        self.assertEqual(result.returncode, 7)
        self.assertIn('RESULT state=wrong-passcode', result.stdout)
        argv = (self.capture / 'argv').read_bytes().split(b'\0')
        self.assertIn(b'/usr/bin/sep-a9-unlock', argv)
        self.assertNotIn(SECRET.encode(), b'\0'.join(argv))
        self.assertNotIn(SECRET.encode(), (self.capture / 'env').read_bytes())
        self.assertEqual((self.capture / 'stdin').read_text(), SECRET, 'exactly the passcode, no newline added')
        self.assertNotIn(SECRET, result.stdout + result.stderr)

    def test_unlock_passes_ready_through_and_refuses_a_second_attempt(self):
        self.fake_unlock_chain(0)
        self.assertEqual(self.run_bin('omarchy-touchid-unlock', stdin='1234').returncode, 0)
        (self.capture / 'stdin').unlink()
        busy = self.run_bin('omarchy-touchid-unlock', stdin='1234', FAKE_FLOCK_BUSY='1')
        self.assertEqual(busy.returncode, 75)
        self.assertIn('RESULT state=busy', busy.stdout)
        self.assertFalse((self.capture / 'stdin').exists(), 'nothing sent while another attempt runs')

    def test_the_lock_is_held_while_the_helper_runs(self):
        # pkexec and sudo close descriptors above 2, so exec would drop the lock.
        source = (BIN / 'omarchy-touchid-unlock').read_text()
        self.assertNotRegex(source, r'(?m)^\s*exec\s+(pkexec|sudo)')
        self.assertIn('pkexec "$helper"\nstatus=$?', source)
        self.assertTrue(source.rstrip().endswith('exit $status'))

    def test_unlock_starts_the_helper_only_while_the_passcode_is_wanted(self):
        # The helper blocks while the boot-time prepare runs: nothing is
        # started then, nor in any state that takes no passcode.
        self.fake_unlock_chain(0)
        for key in ('preparing', 'wrong-final', 'backoff', 'ready', 'failed', 'off'):
            self.set_state(key)
            result = self.run_bin('omarchy-touchid-unlock', stdin=SECRET)
            self.assertEqual(result.returncode, 76, key)
            self.assertFalse((self.capture / 'stdin').exists(), key)
            self.assertNotIn(SECRET, result.stdout + result.stderr)
        self.state.write_text('state=bogus\n')
        self.assertEqual(self.run_bin('omarchy-touchid-unlock', stdin=SECRET).returncode, 76)
        self.set_state('wrong-retry')
        self.assertEqual(self.run_bin('omarchy-touchid-unlock', stdin=SECRET).returncode, 0)
        self.assertEqual((self.capture / 'stdin').read_text(), SECRET)

    @unittest.skipUnless(shutil.which('flock'), 'the real flock is needed')
    def test_a_real_lock_refuses_a_second_attempt(self):
        import fcntl
        self.fake_unlock_chain(0)
        (self.fakes / 'flock').unlink()
        with open(self.runtime / 'omarchy-touchid.lock', 'w') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            busy = self.run_bin('omarchy-touchid-unlock', stdin='1234')
        self.assertEqual(busy.returncode, 75)
        self.assertFalse((self.capture / 'stdin').exists())

    def test_the_setup_terminal_sends_the_passcode_without_argv(self):
        # The terminal fallback's own pipe, run as the script runs it.
        self.fake_unlock_chain(0)
        script = ('passcode="$1"; set -- ; status=0; printf "%s" "$passcode" | omarchy-touchid-unlock >/dev/null 2>&1 '
                  '|| status=$?; echo "$status"')
        source = (BIN / 'omarchy-setup-security-fingerprint').read_text()
        self.assertIn('printf \'%s\' "$passcode" | omarchy-touchid-unlock >/dev/null 2>&1 || status=$?', source)
        self.assertIn('IFS= read -rs -p', source)
        result = subprocess.run(['bash', '-c', script, 'bash', SECRET], env=self.env, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), '0')
        self.assertEqual((self.capture / 'stdin').read_text(), SECRET)
        self.assertNotIn(SECRET.encode(), (self.capture / 'argv').read_bytes())

    # omarchy-touchid-backend

    def test_the_backend_is_the_first_present_descriptor(self):
        result = self.run_bin('omarchy-touchid-backend')
        self.assertEqual(result.returncode, 1, 'no state file and no reader: no backend')
        self.assertEqual(result.stdout, '')
        self.set_state('off')
        result = self.run_bin('omarchy-touchid-backend')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, f'name=sep-a9\nstate={self.state}\nunlock=/usr/bin/sep-a9-unlock\n'
                                        'enrol=/usr/bin/sep-a9-enrol\nsystem=iPadOS\n')
        self.assertEqual(self.run_bin('omarchy-touchid-backend', 'enrol').stdout, '/usr/bin/sep-a9-enrol\n')
        self.assertEqual(self.run_bin('omarchy-touchid-backend', 'bogus').returncode, 2)

    def test_a_backend_counts_by_its_reader_and_takes_only_absolute_paths(self):
        reader = self.root / 'sep-bio'
        (self.backends / 'sep-a9.conf').write_text(
            f'# comment\npresent={reader}\nstate={self.state}\nunlock=relative/helper\n')
        self.assertEqual(self.run_bin('omarchy-touchid-backend').returncode, 1, 'no unlock helper: not a backend')
        (self.backends / 'sep-a9.conf').write_text(
            f'present={reader}\nstate={self.state}\nunlock=/usr/bin/sep-a9-unlock\nenrol=x\nsystem=$(id)\n')
        self.assertEqual(self.run_bin('omarchy-touchid-backend').returncode, 1, 'reader absent, no state file')
        reader.touch()
        result = self.run_bin('omarchy-touchid-backend')
        self.assertEqual(result.returncode, 0)
        self.assertIn('enrol=\n', result.stdout, 'a relative enrolment helper is dropped')
        self.assertRegex(result.stdout, r'system=(iOS|iPadOS)\n', 'a bad name falls back to the model')
        # With no state file a backend's state reads as off.
        self.assertEqual(self.run_bin('omarchy-touchid-state', 'state').stdout, 'off\n')

    def test_the_shipped_descriptor_names_the_sep_a9_service(self):
        text = DESCRIPTOR.read_text()
        for line in ('present=/dev/sep-bio', 'state=/run/sep-a9/shared-state',
                     'unlock=/usr/bin/sep-a9-unlock', 'enrol=/usr/bin/sep-a9-enrol'):
            self.assertIn(line + '\n', text)
        source = (BIN / 'omarchy-touchid-backend').read_text()
        self.assertIn('backends=/usr/lib/omarchy-a/touchid', source)
        self.assertIn('(( EUID != 0 )) && [[ -n ${OMARCHY_TOUCHID_BACKENDS:-} ]]', source)

    # omarchy-touchid-enrol

    def fake_enrol_chain(self, helper_exit, result_line):
        self.capture = self.root / 'capture'
        self.capture.mkdir(exist_ok=True)
        write_exe(self.fakes / 'flock', '#!/bin/bash\n[[ -n ${FAKE_FLOCK_BUSY:-} ]] && exit 1\nexit 0\n')
        write_exe(self.fakes / 'pkexec', f'''#!/bin/bash
printf '%s\\0' "$0" "$@" > "{self.capture}/argv"
env -0 > "{self.capture}/env"
cat > "{self.capture}/stdin"
echo "ENROL phase=checking"
echo "ENROL touch=1 of=12 percent=8 guidance=place taken=1"
echo "{result_line}"
exit {helper_exit}
''')

    def test_enrol_hands_passcode_and_cancel_on_stdin_only(self):
        self.set_state('ready')
        self.fake_enrol_chain(0, 'RESULT enrol=done uuid=0123456789abcdef0123456789abcdef fingers=4 again=ipados detail=')
        result = self.run_bin('omarchy-touchid-enrol', '--name', 'Desk', stdin=SECRET + '\ncancel\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('ENROL touch=1 of=12', result.stdout)
        self.assertIn('RESULT enrol=done', result.stdout)
        argv = (self.capture / 'argv').read_bytes().split(b'\0')
        self.assertEqual(argv[1:4], [b'/usr/bin/sep-a9-enrol', b'--name', b'Desk'])
        self.assertNotIn(SECRET.encode(), b'\0'.join(argv))
        self.assertNotIn(SECRET.encode(), (self.capture / 'env').read_bytes())
        self.assertEqual((self.capture / 'stdin').read_text(), SECRET + '\ncancel\n')

    def test_enrol_runs_only_when_touch_id_is_on_and_not_busy(self):
        self.fake_enrol_chain(0, 'RESULT enrol=done uuid=- fingers=4 again=ipados detail=')
        for key in ('preparing', 'needs', 'wrong-retry', 'backoff', 'failed', 'off'):
            self.set_state(key)
            result = self.run_bin('omarchy-touchid-enrol', stdin=SECRET + '\n')
            self.assertEqual(result.returncode, 76, key)
            self.assertIn('RESULT enrol=refused', result.stdout)
            self.assertFalse((self.capture / 'stdin').exists(), key)
        self.set_state('ready')
        busy = self.run_bin('omarchy-touchid-enrol', stdin=SECRET + '\n', FAKE_FLOCK_BUSY='1')
        self.assertEqual(busy.returncode, 75)
        self.assertFalse((self.capture / 'stdin').exists())
        self.assertEqual(self.run_bin('omarchy-touchid-enrol', '--name', 'a\nb', stdin='x\n').returncode, 2)
        # A backend without an enrolment helper offers none.
        (self.backends / 'sep-a9.conf').write_text(f'state={self.state}\nunlock=/usr/bin/sep-a9-unlock\n')
        self.assertEqual(self.run_bin('omarchy-touchid-enrol', stdin=SECRET + '\n').returncode, 3)
        self.assertFalse((self.capture / 'stdin').exists())

    def test_enrol_passes_the_helpers_exit_through(self):
        self.set_state('ready')
        self.fake_enrol_chain(8, 'RESULT enrol=unfinished uuid=- fingers=3 again=reboot detail=write stopped')
        result = self.run_bin('omarchy-touchid-enrol', stdin=SECRET + '\n')
        self.assertEqual(result.returncode, 8)
        self.assertIn('RESULT enrol=unfinished', result.stdout)
        source = (BIN / 'omarchy-touchid-enrol').read_text()
        self.assertNotRegex(source, r'(?m)^\s*exec\s+(pkexec|sudo)')
        self.assertIn('exec 9>"$lock_dir/omarchy-touchid.lock"', source)
        self.assertIn('exec 9>"$lock_dir/omarchy-touchid.lock"', (BIN / 'omarchy-touchid-unlock').read_text())

    # Detection, settings, removal, lock PAM

    def test_a_touch_id_backend_counts_as_a_reader_before_fprintd_sees_one(self):
        self.assertEqual(self.run_bin('omarchy-hw-fingerprint').returncode, 1)
        for key in ('off', 'preparing', 'needs', 'ready', 'failed'):
            self.set_state(key)
            self.assertEqual(self.run_bin('omarchy-hw-fingerprint').returncode, 0, key)
        self.state.unlink()
        self.assertEqual(self.run_bin('omarchy-hw-fingerprint').returncode, 1)

    def test_shared_settings_show_state_and_never_enroll(self):
        self.set_state('ready')
        result = self.run_bin('omarchy-setup-security-fingerprint', stdin='')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Fingers are iPadOS's", result.stdout)
        self.assertIn('Fingers:             3', result.stdout)
        self.assertNotIn('fprintd-enroll', self.calls())
        self.assertNotIn('pacman', self.calls())
        self.assertNotIn('sudo', self.calls())

    def test_shared_settings_report_attempts_and_failure(self):
        self.set_state('wrong-retry')
        out = self.run_bin('omarchy-setup-security-fingerprint', stdin='').stdout
        self.assertIn('Failed attempts:     2 (shared with iPadOS)', out)
        self.assertNotIn('Fingers:', out)
        self.set_state('failed')
        out = self.run_bin('omarchy-setup-security-fingerprint', stdin='').stdout
        self.assertIn('keybag load refused', out)
        self.assertIn('restart to try again', out)

    def test_linux_own_mode_keeps_the_enrollment_wizard(self):
        result = self.run_bin('omarchy-setup-security-fingerprint', stdin='')
        self.assertEqual(result.returncode, 1)
        self.assertIn('No fingerprint sensor detected', result.stdout)
        self.assertNotIn('iPadOS', result.stdout)

    def test_shared_removal_turns_off_unlock_and_deletes_nothing(self):
        self.set_state('ready')
        result = self.run_bin('omarchy-remove-security-fingerprint')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('stay in iPadOS', result.stdout)
        calls = self.calls()
        self.assertNotIn('fprintd-delete', calls)
        self.assertNotIn('/var/lib/fprint', calls)
        self.assertNotIn('omarchy-pkg-drop', calls)
        self.assertNotIn('lifecycle', calls)

    def test_apply_lock_keeps_the_fingerprint_choice_in_shared_mode(self):
        self.set_state('needs')
        result = self.run_bin('omarchy-apply-lock')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('keeping', result.stdout)
        self.assertNotIn('rm -f /etc/pam.d/omarchy-lock-fingerprint', self.calls())
        self.assertNotIn('tee /etc/pam.d/omarchy-lock-fingerprint', self.calls())

    def test_apply_lock_turns_fingerprint_on_and_off_when_told(self):
        self.set_state('needs')
        self.assertEqual(self.run_bin('omarchy-apply-lock', '--fingerprint', 'on').returncode, 0)
        self.assertIn('tee /etc/pam.d/omarchy-lock-fingerprint', self.calls())
        self.assertEqual(self.run_bin('omarchy-apply-lock', '--fingerprint', 'off').returncode, 0)
        self.assertIn('rm -f /etc/pam.d/omarchy-lock-fingerprint', self.calls())
        self.assertEqual(self.run_bin('omarchy-apply-lock', '--fingerprint').returncode, 2)

    def test_apply_lock_finds_the_resume_files_without_omarchy_path(self):
        # sudo resets the environment: the files come from the installed tree.
        self.set_state('needs')
        env = {k: v for k, v in self.env.items() if k != 'OMARCHY_PATH'}
        result = subprocess.run(['bash', str(BIN / 'omarchy-apply-lock'), '--fingerprint', 'on'], env=env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('/usr/share/omarchy/default/systemd/system-sleep/fprintd-resume '
                      '/usr/lib/systemd/system-sleep/fprintd-resume', self.calls())
        self.assertIn('/usr/share/omarchy/default/systemd/system/fprintd.service.d/10-stop-timeout.conf', self.calls())

    def test_apply_lock_off_shared_mode_still_follows_enrollment(self):
        # No /usr/bin/fprintd-list on the host: "no fingers", so it is removed as before.
        if Path('/usr/bin/fprintd-list').exists():
            self.skipTest('the host has a real fprintd-list')
        self.assertEqual(self.run_bin('omarchy-apply-lock').returncode, 0)
        self.assertIn('rm -f /etc/pam.d/omarchy-lock-fingerprint', self.calls())

    def test_same_pin_option_is_on_by_default_and_toggles(self):
        toggles = self.home / '.local/state/omarchy/toggles'
        off = toggles / 'touchid-same-pin-off'
        self.set_state('needs')
        self.assertIn('Same PIN:            on', self.run_bin('omarchy-setup-security-fingerprint', stdin='').stdout)
        self.assertEqual(self.run_bin('omarchy-toggle-touchid-same-pin').returncode, 0)
        self.assertTrue(off.exists())
        self.assertIn('Same PIN:            off', self.run_bin('omarchy-setup-security-fingerprint', stdin='').stdout)
        self.assertEqual(self.run_bin('omarchy-toggle-touchid-same-pin').returncode, 0)
        self.assertFalse(off.exists())
        self.run_bin('omarchy-toggle-touchid-same-pin', 'on')
        self.assertFalse(off.exists())
        self.run_bin('omarchy-toggle-touchid-same-pin', 'off')
        self.assertTrue(off.exists())
        # The earlier opt-in flag means on, and goes when turned off.
        off.unlink()
        (toggles / 'touchid-same-pin').touch()
        self.run_bin('omarchy-toggle-touchid-same-pin', 'off')
        self.assertTrue(off.exists())
        self.assertFalse((toggles / 'touchid-same-pin').exists())
        self.assertEqual(self.run_bin('omarchy-toggle-touchid-same-pin', 'maybe').returncode, 2)

    # The hand-over through omarchy-touchid-unlock --handover

    def handover_chain(self, helper_exit):
        """A fake pkexec that also records whether the off flag existed while it ran."""
        self.fake_unlock_chain(helper_exit)
        self.off = self.home / '.local/state/omarchy/toggles/touchid-same-pin-off'
        write_exe(self.fakes / 'pkexec', f'''#!/bin/bash
[[ -e "{self.off}" ]] && echo yes > "{self.capture}/off-while-running"
cat > "{self.capture}/stdin"
echo "RESULT state=wrong-passcode failed_attempts=1 backoff_seconds=0"
exit {helper_exit}
''')

    def test_a_wrong_hand_over_switches_the_hand_over_off_for_good(self):
        self.handover_chain(7)
        result = self.run_bin('omarchy-touchid-unlock', '--handover', stdin='123456')
        self.assertEqual(result.returncode, 7)
        self.assertTrue(self.off.exists())
        self.assertTrue((self.capture / 'off-while-running').exists(), 'off before the attempt: a crash keeps it off')
        self.assertIn('Same PIN:            off', self.run_bin('omarchy-setup-security-fingerprint', stdin='').stdout)

    def test_a_hand_over_that_spent_no_wrong_attempt_stays_on(self):
        for code in (0, 5, 126, 127):
            with self.subTest(code=code):
                self.handover_chain(code)
                self.assertEqual(self.run_bin('omarchy-touchid-unlock', '--handover', stdin='123456').returncode, code)
                self.assertFalse(self.off.exists())
                shutil.rmtree(self.capture)
        for code in (4, 1):
            with self.subTest(code=code):
                self.handover_chain(code)
                self.run_bin('omarchy-touchid-unlock', '--handover', stdin='123456')
                self.assertTrue(self.off.exists(), 'a stop or an unknown result keeps it off')
                self.off.unlink()
                shutil.rmtree(self.capture)

    def test_a_hand_over_turned_off_on_disk_sends_nothing(self):
        # The shell's copy of the flag can be stale: the wrapper checks the disk.
        self.handover_chain(0)
        self.off.parent.mkdir(parents=True, exist_ok=True)
        self.off.touch()
        result = self.run_bin('omarchy-touchid-unlock', '--handover', stdin='123456')
        self.assertEqual(result.returncode, 77)
        self.assertFalse((self.capture / 'stdin').exists())
        self.assertTrue(self.off.exists(), 'and it stays off')
        self.assertEqual(self.run_bin('omarchy-touchid-unlock', stdin='123456').returncode, 0,
                         'the step is not the hand-over')

    def test_a_hand_over_that_sends_nothing_changes_nothing(self):
        self.handover_chain(7)
        for key in ('preparing', 'ready', 'backoff'):
            self.set_state(key)
            self.assertEqual(self.run_bin('omarchy-touchid-unlock', '--handover', stdin='123456').returncode, 76)
            self.assertFalse(self.off.exists(), key)
            self.assertFalse((self.capture / 'stdin').exists(), key)
        busy = self.run_bin('omarchy-touchid-unlock', '--handover', stdin='123456', FAKE_FLOCK_BUSY='1')
        self.assertEqual(busy.returncode, 75)
        self.assertFalse(self.off.exists())

    def test_without_handover_the_flag_is_left_alone(self):
        self.handover_chain(7)
        self.assertEqual(self.run_bin('omarchy-touchid-unlock', stdin='123456').returncode, 7)
        self.assertFalse(self.off.exists(), 'a wrong passcode typed in the step is not the PIN')
        self.assertEqual(self.run_bin('omarchy-touchid-unlock', '--bogus', stdin='1').returncode, 2)

    # The installer's PIN check

    def test_apply_lock_keeps_the_installers_pin_check(self):
        pam = self.root / 'omarchy-lock-password'
        pam.write_text('#%PAM-1.0\nauth required pam_exec.so expose_authtok quiet /usr/lib/orchard/pin-check\n'
                       'account include system-local-login\n')
        self.set_state('needs')
        for args in ((), ('--fingerprint', 'on'), ('--fingerprint', 'off')):
            with self.subTest(args=args):
                self.log.write_text('')
                result = self.run_bin('omarchy-apply-lock', *args, OMARCHY_TEST_LOCK_PASSWORD_PAM=str(pam))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Keeping the installer's lock screen PIN check.", result.stdout)
                self.assertNotIn('omarchy-lock-password', self.calls())
                self.assertNotIn('greetd', self.calls())
        self.run_bin('omarchy-apply-lock', '--fingerprint', 'on', OMARCHY_TEST_LOCK_PASSWORD_PAM=str(pam))
        self.assertIn('tee /etc/pam.d/omarchy-lock-fingerprint', self.calls(),
                      'the fingerprint service is a separate file next to the PIN check')
        # Without the installer's check the account-password service is written, as upstream.
        pam.write_text('#%PAM-1.0\nauth include system-local-login\n')
        self.log.write_text('')
        self.run_bin('omarchy-apply-lock', '--fingerprint', 'on', OMARCHY_TEST_LOCK_PASSWORD_PAM=str(pam))
        self.assertIn('tee /etc/pam.d/omarchy-lock-password', self.calls())

    def test_only_apply_lock_writes_the_lock_password_service_and_nothing_writes_greetd(self):
        writers = []
        for path in sorted(p for p in BIN.iterdir() if p.is_file()):
            text = path.read_text(errors='replace')
            if re.search(r'(tee|sed -i|rm -f|install|cp|mv)[^\n]*(/etc/pam\.d/omarchy-lock-password|lock_password_pam\b)', text):
                writers.append(path.name)
            self.assertNotRegex(text, r'(tee|sed -i|rm -f|install|cp|mv)[^\n]*/etc/pam\.d/greetd', path.name)
        self.assertEqual(writers, ['omarchy-apply-lock'])
        source = (BIN / 'omarchy-apply-lock').read_text()
        guard = source[source.index("if grep -qs '/usr/lib/orchard/pin-check'"):]
        self.assertLess(guard.index('else'), guard.index('as_root tee "$lock_password_pam"'))
        self.assertIn('(( EUID != 0 )) && [[ -n ${OMARCHY_TEST_LOCK_PASSWORD_PAM:-} ]]', source,
                      'root always reads the real file')


if __name__ == '__main__':
    unittest.main()


@unittest.skipUnless(shutil.which('node'), 'node is required for the Touch ID model')
class TouchIdEnrolModelTests(unittest.TestCase):
    def run_node(self, body):
        script = "const assert = require('node:assert/strict');\nconst M = require(process.argv[1]);\n" + body
        result = subprocess.run(['node', '-e', script, str(MODEL)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_backend_output_and_the_system_name(self):
        self.run_node(r'''
const b = M.parseBackend('name=sep-a9\nstate=/run/sep-a9/shared-state\nunlock=/usr/bin/sep-a9-unlock\nenrol=/usr/bin/sep-a9-enrol\nsystem=iPadOS\n');
assert.deepEqual(b, {name: 'sep-a9', state: '/run/sep-a9/shared-state', unlock: '/usr/bin/sep-a9-unlock', enrol: '/usr/bin/sep-a9-enrol', system: 'iPadOS'});
assert.equal(M.parseBackend('').name, '');
assert.equal(M.parseBackend('name=x\nstate=rel\nunlock=/u\n').name, '', 'a relative state file is no backend');
assert.equal(M.parseBackend('name=x\nstate=/s\nunlock=/u\n').system, 'iOS');
assert.equal(M.withSystem('Enter your %1 passcode, %1', 'iPadOS'), 'Enter your iPadOS passcode, iPadOS');
''')

    def test_enrolment_is_offered_once_on_and_never_retried(self):
        self.run_node(r'''
const backend = {enrol: '/usr/bin/sep-a9-enrol'};
const ready = M.parse('state=ready\nfingers=1\n');
assert.equal(M.canEnrol(ready, backend, false), true);
assert.equal(M.canEnrol(ready, {enrol: ''}, false), false, 'no helper');
assert.equal(M.canEnrol(ready, backend, true), false, 'blocked until a restart');
assert.equal(M.canEnrol(M.parse('state=needs-passcode\nretries_allowed=1\n'), backend, false), false);
assert.equal(M.canSubmitEnrol(ready, backend, false, true, '1234'), false, 'one at a time');
assert.equal(M.canSubmitEnrol(ready, backend, false, false, ''), false);
assert.equal(M.enrolInput('1234'), '1234\n');
assert.equal(M.enrolInput('12\n34'), '', 'a line break cannot be sent whole');
const wrong = M.enrolOutcome(7, M.parseEnrolLine('RESULT enrol=wrong-passcode uuid=- fingers=1 again=reboot detail=no token'));
assert.equal(wrong.message, 'touchid.enrolWrongPasscode');
assert.equal(wrong.blockedThisBoot, true);
const done = M.enrolOutcome(0, M.parseEnrolLine('RESULT enrol=done uuid=0123456789abcdef0123456789abcdef fingers=2 again=ipados detail='));
assert.equal(done.error, false);
assert.equal(done.startSystemFirst, true);
assert.equal(done.blockedThisBoot, false);
const refused = M.enrolOutcome(4, M.parseEnrolLine('RESULT enrol=refused uuid=- fingers=5 again=now detail=five fingers'));
assert.equal(refused.message, 'touchid.enrolRefused');
assert.equal(refused.detail, 'five fingers');
assert.equal(refused.blockedThisBoot, false);
for (const code of [8]) {
  const u = M.enrolOutcome(code, null);
  assert.equal(u.unfinished, true);
  assert.equal(u.message, 'touchid.enrolUnfinished');
}
assert.equal(M.enrolOutcome(9, null).blockedThisBoot, true, 'a cancel wants a restart');
''')

    def test_enrol_lines_and_cancel(self):
        self.run_node(r'''
assert.deepEqual(M.parseEnrolLine('ENROL phase=touch'), {kind: 'phase', phase: 'touch'});
assert.deepEqual(M.parseEnrolLine('ENROL touch=3 of=12 percent=25 guidance=lift taken=0'),
  {kind: 'touch', n: 3, of: 12, percent: 25, guidance: 'lift', taken: false});
const r = M.parseEnrolLine('RESULT enrol=refused uuid=- fingers=1 again=ipados detail=files grown by Linux that iPadOS has not saved yet');
assert.equal(r.again, 'ipados');
assert.equal(r.detail, 'files grown by Linux that iPadOS has not saved yet');
assert.equal(M.parseEnrolLine('RESULT state=ready failed_attempts=0 backoff_seconds=0'), null, 'an unlock result is not an enrolment');
assert.equal(M.parseEnrolLine('noise'), null);
assert.equal(M.enrolPhaseText('touch', {taken: false}), 'touchid.enrolTouchAgain');
assert.equal(M.enrolPhaseText('saving', null), 'touchid.enrolSaving');
assert.equal(M.canCancelEnrol('touch'), true);
assert.equal(M.canCancelEnrol('saving'), false, 'no cancel once the last touch is taken');
''')


class TouchIdSettingsPageTests(unittest.TestCase):
    def test_the_fingerprint_row_opens_the_touch_id_page(self):
        layout = (PROJECT / 'desktop/shell/shell/settings/SettingsLayout.js').read_text()
        self.assertIn('{ entry: "setup.security.fingerprint", page: "touchid" }', layout)
        content = (PROJECT / 'desktop/shell/shell/settings/SettingsContent.qml').read_text()
        self.assertIn('touchid: "TouchId"', content)
        self.assertIn('touchid: "setup.security.fingerprint"', content)

    def test_the_page_never_takes_a_passcode(self):
        page = PAGE.read_text()
        self.assertNotIn('TextInput', page)
        self.assertNotIn('omarchy-touchid-unlock', page)
        self.assertNotIn('omarchy-touchid-enrol', page)
        self.assertIn('["omarchy-shell", "touchid", "open"]', page)
        self.assertIn('["omarchy-shell", "touchid", "enrol"]', page)
