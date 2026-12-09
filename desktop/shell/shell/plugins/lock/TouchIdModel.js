// Touch ID shared with iOS: the Touch ID backend's state file and what the
// desktop may offer for each state. Every passcode attempt costs one of
// iOS's own failed attempts, so nothing here ever retries on its own: an
// attempt starts only from a person's explicit submit, or from the hand-over
// of the screen PIN after the lock screen's PAM check succeeded.

var STATES = ["off", "preparing", "needs-passcode", "unlocking", "ready", "wrong-passcode", "backoff", "failed"]

// Exit codes of omarchy-touchid-unlock (the helper's, plus 75 for "another
// attempt is running, nothing sent").
var EXIT_READY = 0
var EXIT_STOPPED = 4
var EXIT_NO_CONSENT = 5
var EXIT_WRONG = 7
var EXIT_BUSY = 75
// omarchy-touchid-unlock's own: the state was not waiting for a passcode.
var EXIT_NOT_WAITING = 76
// omarchy-touchid-unlock --handover: the hand-over was off on disk.
var EXIT_HANDOVER_OFF = 77
// pkexec: not authorised (126) or authorisation failed (127). The helper
// never ran, so no iOS attempt was spent.
var EXIT_NOT_AUTHORIZED = 126
var EXIT_AUTH_FAILED = 127

// Transitional states are re-read on a slow timer as well as on file events,
// so a missed event cannot leave the sheet stale. Never faster than this.
var RECHECK_MS = 5000

function count(value) {
  var s = String(value === undefined || value === null ? "" : value).trim()
  if (!/^[0-9]{1,6}$/.test(s)) return 0
  return parseInt(s, 10)
}

function clean(value) {
  return String(value || "").replace(/[^\x20-\x7e]/g, "").slice(0, 160)
}

// A missing file (null or undefined text) is state=off. A file that exists but
// says nothing usable is "unknown": shared mode, but nothing is offered.
function parse(text) {
  var s = { state: "off", detail: "", failedAttempts: 0, backoffSeconds: 0, retriesAllowed: false, fingers: 0 }
  if (text === null || text === undefined) return s
  s.state = "unknown"
  var lines = String(text).split(/\r?\n/)
  for (var i = 0; i < lines.length; i++) {
    var line = lines[i]
    var eq = line.indexOf("=")
    if (eq <= 0) continue
    var key = line.slice(0, eq)
    var value = line.slice(eq + 1)
    if (key === "state") s.state = STATES.indexOf(value) >= 0 ? value : "unknown"
    else if (key === "detail") s.detail = clean(value)
    else if (key === "failed_attempts") s.failedAttempts = count(value)
    else if (key === "backoff_seconds") s.backoffSeconds = count(value)
    else if (key === "retries_allowed") s.retriesAllowed = value === "1"
    else if (key === "fingers") s.fingers = count(value)
  }
  return s
}

// omarchy-touchid-backend's output: the backend's name, state file, helpers
// and the name of the device's own system. Anything else (no backend, a
// relative path) reads as no backend.
function parseBackend(text) {
  var b = { name: "", state: "", unlock: "", enrol: "", system: "iOS" }
  var lines = String(text || "").split(/\r?\n/)
  for (var i = 0; i < lines.length; i++) {
    var eq = lines[i].indexOf("=")
    if (eq <= 0) continue
    var key = lines[i].slice(0, eq)
    var value = lines[i].slice(eq + 1)
    if (key === "name" && /^[A-Za-z0-9._-]+$/.test(value)) b.name = value
    else if ((key === "state" || key === "unlock" || key === "enrol") && value.charAt(0) === "/") b[key] = value
    else if (key === "system" && /^[A-Za-z0-9. ]{1,24}$/.test(value)) b.system = value
  }
  if (!b.name || !b.state || !b.unlock) return { name: "", state: "", unlock: "", enrol: "", system: "iOS" }
  return b
}

// A text with the device's system in place of %1 ("iPadOS", "iOS").
function withSystem(text, system) {
  return String(text || "").split("%1").join(String(system || "iOS"))
}

function shared(s) {
  return !!s && s.state !== "off"
}

// What the sheet shows:
//   hidden    not in shared mode
//   starting  the Secure Enclave is starting ("Touch ID is starting")
//   prompt    ask for the iOS passcode
//   unlocking an attempt is running
//   backoff   iOS makes us wait; offer nothing
//   noRetry   a wrong passcode and no more attempts in this boot
//   failed    stopped; a restart is needed
//   ready     Touch ID works
//   unknown   a state this build does not know; offer nothing
function view(s) {
  if (!shared(s)) return "hidden"
  switch (s.state) {
    case "preparing": return "starting"
    case "needs-passcode": return "prompt"
    case "wrong-passcode": return s.retriesAllowed ? "prompt" : "noRetry"
    case "unlocking": return "unlocking"
    case "backoff": return "backoff"
    case "failed": return "failed"
    case "ready": return "ready"
  }
  return "unknown"
}

function transitional(s) {
  var v = view(s)
  return v === "starting" || v === "unlocking" || v === "backoff" || v === "unknown"
}

function canSubmit(s, inFlight, passcode) {
  return view(s) === "prompt" && !inFlight && String(passcode || "").length > 0
}

// After the first successful session unlock of a boot the passcode step is
// offered once, without blocking the desktop: when the screen PIN could not
// turn Touch ID on (the hand-over is off, the unlock came while Touch ID was
// still starting, or it came some other way). Also when the state asks for
// the passcode only later.
function shouldOfferAfterUnlock(s, alreadyOffered) {
  return !alreadyOffered && view(s) === "prompt"
}

// The hand-over of the screen PIN to the iOS unlock is on unless its off
// flag exists: on by default, as on iOS, where the one passcode entered
// after a restart unlocks the device and turns Touch ID on. The flag is
// written when the person turns it off, and by the desktop after the PIN
// turned out not to be the iOS passcode, so it never spends a second
// iOS attempt on its own.
function handoverEnabled(offFlagPresent) {
  return offFlagPresent !== true
}

// The hand-over: only after PAM accepted the PIN, so a mistyped PIN never
// costs an iOS attempt. Only from needs-passcode with no failed attempt
// yet: after a wrong passcode the PIN is evidently not the passcode, and
// sending it again on every unlock would burn iOS attempts. At most once
// per boot. Any other state (still starting, an attempt running) sends
// nothing and keeps nothing: the step asks later instead.
function shouldForwardPin(opts) {
  var o = opts || {}
  var s = o.state
  return o.optIn === true
    && o.pamSucceeded === true
    && !!s && s.state === "needs-passcode"
    && s.failedAttempts === 0
    && o.alreadyForwarded !== true
    && o.inFlight !== true
    && String(o.secret || "").length > 0
}

// What follows a hand-over attempt, from omarchy-touchid-unlock's outcome:
//   disableHandover  write the off flag (the PIN is not the iOS passcode)
//   openStep         show the passcode step now, with its message
//   message          the step's message key, or ""
//   notify           a notification key ("" for none); "failed" waits for the
//                    state file's detail
//   offered          the step needs no later offer in this boot (when it is
//                    not opened now)
function handoverFollowUp(outcome) {
  switch (outcome) {
    case "ready":
      return { disableHandover: false, openStep: false, message: "", notify: "touchid.notifyOn", offered: true }
    case "wrong":
      return { disableHandover: true, openStep: true, message: "touchid.pinNotPasscode", notify: "touchid.notifyNeedsPasscode", offered: true }
    case "busy":
      return { disableHandover: false, openStep: false, message: "", notify: "", offered: false }
    case "notWaiting":
      // The state moved on between the check and the start; the usual offer
      // still comes if it asks for the passcode.
      return { disableHandover: false, openStep: false, message: "", notify: "", offered: false }
    case "noConsent":
      return { disableHandover: false, openStep: false, message: "", notify: "touchid.noConsent", offered: true }
    case "handoverOff":
      // Turned off on disk meanwhile: nothing was sent; ask instead.
      return { disableHandover: true, openStep: false, message: "", notify: "touchid.notifyNeedsPasscode", offered: false }
    case "notAuthorized":
      // pkexec refused before the helper ran (a shell outside the active
      // session): nothing was spent, the hand-over stays on.
      return { disableHandover: false, openStep: false, message: "", notify: "failed", offered: false }
  }
  // Stopped, or a result this version does not know: an attempt may have
  // been spent, so the wrapper kept the hand-over off (as here). Say so; the
  // step is still offered later if the state asks for the passcode again.
  return { disableHandover: true, openStep: false, message: "", notify: "failed", offered: false }
}

// The line the lock screen shows in shared mode, where the fingerprint hint
// would be (an i18n key, or "" for none). Before ready there is no finger to
// offer, so it says what the passcode will do instead.
function lockNotice(s, handoverOn, forwarded) {
  switch (view(s)) {
    case "starting": return "touchid.lockStarting"
    case "prompt":
      return handoverOn && forwarded !== true && s.state === "needs-passcode" && s.failedAttempts === 0
        ? "touchid.lockNeedsPasscode" : "touchid.lockNeedsSystemPasscode"
    case "unlocking": return "touchid.unlocking"
    case "backoff":
    case "noRetry":
    case "failed":
    case "unknown":
      return "touchid.lockOff"
  }
  return ""
}

// The lock screen's fingerprint offer in shared mode comes from the state
// file, not from asking fprintd: the backend writes fprintd's store just
// before ready, so ready with fingers is what fprintd would list, and the
// shell's own polkit standing (an SSH-started shell is not the active
// session) cannot turn a read-only probe into "reader unavailable".
function sharedFingerprintProbe(s, pamConfigured) {
  return pamConfigured === true && view(s) === "ready" && s.fingers > 0 ? "yes" : "no"
}

// The helper's final "RESULT state=... failed_attempts=N backoff_seconds=N".
function parseResult(output) {
  var lines = String(output || "").split(/\r?\n/)
  for (var i = lines.length - 1; i >= 0; i--) {
    var line = lines[i].trim()
    if (line.indexOf("RESULT ") !== 0) continue
    var r = { state: "unknown", failedAttempts: 0, backoffSeconds: 0 }
    var parts = line.slice(7).split(/\s+/)
    for (var j = 0; j < parts.length; j++) {
      var eq = parts[j].indexOf("=")
      if (eq <= 0) continue
      var key = parts[j].slice(0, eq)
      var value = parts[j].slice(eq + 1)
      if (key === "state") r.state = STATES.indexOf(value) >= 0 || value === "busy" ? value : "unknown"
      else if (key === "failed_attempts") r.failedAttempts = count(value)
      else if (key === "backoff_seconds") r.backoffSeconds = count(value)
    }
    return r
  }
  return null
}

function exitOutcome(code) {
  switch (code) {
    case EXIT_READY: return "ready"
    case EXIT_WRONG: return "wrong"
    case EXIT_STOPPED: return "stopped"
    case EXIT_NO_CONSENT: return "noConsent"
    case EXIT_BUSY: return "busy"
    case EXIT_NOT_WAITING: return "notWaiting"
    case EXIT_HANDOVER_OFF: return "handoverOff"
    case EXIT_NOT_AUTHORIZED:
    case EXIT_AUTH_FAILED:
      return "notAuthorized"
  }
  return "error"
}

// backoff_seconds counts from when the file was read (the contract does not
// say whether the service rewrites it as it runs down).
function backoffRemaining(s, readAtMs, nowMs) {
  if (!s || s.backoffSeconds <= 0) return 0
  var elapsed = Math.max(0, Math.floor((nowMs - readAtMs) / 1000))
  return Math.max(0, s.backoffSeconds - elapsed)
}

function formatDuration(seconds) {
  var n = Math.max(0, Math.floor(seconds))
  var h = Math.floor(n / 3600)
  var m = Math.floor((n % 3600) / 60)
  var sec = n % 60
  var two = function(x) { return x < 10 ? "0" + x : String(x) }
  return h > 0 ? h + ":" + two(m) + ":" + two(sec) : m + ":" + two(sec)
}

// Keypad input: digits only, at most 16 of them (iOS custom numeric codes
// can be longer than six). Alphanumeric passcodes use the text field instead.
function keypadAppend(current, digit) {
  var c = String(current || "")
  if (!/^[0-9]$/.test(String(digit)) || c.length >= 16) return c
  return c + digit
}

// Adding a finger to iOS's set (omarchy-touchid-enrol). The Secure Enclave
// takes a new finger only with a token made from the iOS passcode, so the
// passcode step asks for it, and the backend's helper does the enrolment.
// A wrong passcode spends an iOS attempt and allows no second try in this
// boot; nothing here retries.
var ENROL_EXIT_DONE = 0
var ENROL_EXIT_REFUSED = 4
var ENROL_EXIT_NOT_SHARED = 5
var ENROL_EXIT_WRONG = 7
var ENROL_EXIT_UNFINISHED = 8
var ENROL_EXIT_CANCELLED = 9
var ENROL_EXIT_NO_HELPER = 3
var ENROL_EXIT_BUSY = 75
var ENROL_EXIT_NOT_READY = 76
var ENROL_PHASES = ["checking", "passcode", "touch", "saving", "writing", "confirming", "done"]
var ENROL_RESULTS = ["done", "refused", "not-shared", "wrong-passcode", "stopped", "cancelled", "unfinished", "busy"]

// Enrolment is offered once Touch ID is on, where the backend has a helper
// for it, and not after a stop that wants a restart first.
function canEnrol(s, backend, blockedThisBoot) {
  return view(s) === "ready" && !!backend && String(backend.enrol || "").length > 0 && blockedThisBoot !== true
}

function canSubmitEnrol(s, backend, blockedThisBoot, inFlight, passcode) {
  return canEnrol(s, backend, blockedThisBoot) && !inFlight && String(passcode || "").length > 0
}

// What goes to the helper's stdin first: the passcode, newline-terminated
// (stdin then stays open for "cancel"). A passcode with a line break could
// not be sent whole, so it is refused here.
function enrolInput(passcode) {
  var p = String(passcode || "")
  if (p.length === 0 || /[\r\n]/.test(p)) return ""
  return p + "\n"
}

function words(text) {
  var out = {}
  var parts = String(text || "").trim().split(/\s+/)
  for (var i = 0; i < parts.length; i++) {
    var eq = parts[i].indexOf("=")
    if (eq > 0) out[parts[i].slice(0, eq)] = parts[i].slice(eq + 1)
  }
  return out
}

// One line of the helper's stdout:
//   { kind: "phase", phase }
//   { kind: "touch", n, of, percent, guidance, taken }
//   { kind: "result", result, uuid, fingers, again, detail }
// or null for anything else.
function parseEnrolLine(line) {
  var text = String(line || "").replace(/\r$/, "")
  if (text.indexOf("ENROL ") === 0) {
    var w = words(text.slice(6))
    if (w.phase !== undefined) return { kind: "phase", phase: ENROL_PHASES.indexOf(w.phase) >= 0 ? w.phase : "unknown" }
    if (w.touch !== undefined) {
      var guidance = ["place", "lift", "hold", "none"].indexOf(w.guidance) >= 0 ? w.guidance : "none"
      return { kind: "touch", n: count(w.touch), of: count(w.of), percent: Math.min(100, count(w.percent)),
               guidance: guidance, taken: w.taken !== "0" }
    }
    return null
  }
  if (text.indexOf("RESULT ") === 0) {
    var cut = text.indexOf(" detail=")
    var head = cut >= 0 ? text.slice(7, cut) : text.slice(7)
    var r = words(head)
    if (r.enrol === undefined) return null
    var again = ["now", "reboot", "ipados"].indexOf(r.again) >= 0 ? r.again : "now"
    return { kind: "result", result: ENROL_RESULTS.indexOf(r.enrol) >= 0 ? r.enrol : "unknown",
             uuid: /^[0-9a-fA-F]{32}$/.test(r.uuid || "") ? r.uuid : "", fingers: count(r.fingers),
             again: again, detail: cut >= 0 ? clean(text.slice(cut + 8)) : "" }
  }
  return null
}

// The outcome of an enrolment, from the exit code and the RESULT line (the
// line wins where it says more): the step's message key, whether it is an
// error, whether enrolment stays closed until a restart, and whether the
// person must restart Linux and unlock here before starting iOS.
function enrolOutcome(code, result) {
  var r = result || { result: "", again: "now", detail: "" }
  var out = { message: "touchid.enrolStopped", error: true, blockedThisBoot: false, unfinished: false,
              startSystemFirst: false, detail: r.detail || "" }
  var name = r.result
  if (!name) {
    name = ({ 0: "done", 4: "stopped", 5: "not-shared", 7: "wrong-passcode", 8: "unfinished", 9: "cancelled",
              3: "refused", 75: "busy", 76: "refused" })[code] || "unknown"
  }
  switch (name) {
    case "done":
      out.message = "touchid.enrolDone"; out.error = false; out.startSystemFirst = true; break
    case "refused":
      out.message = "touchid.enrolRefused"; break
    case "not-shared":
      out.message = "touchid.noConsent"; break
    case "wrong-passcode":
      out.message = "touchid.enrolWrongPasscode"; out.blockedThisBoot = true; break
    case "cancelled":
      out.message = "touchid.enrolCancelled"; out.blockedThisBoot = true; break
    case "unfinished":
      out.message = "touchid.enrolUnfinished"; out.blockedThisBoot = true; out.unfinished = true; break
    case "busy":
      out.message = "touchid.busy"; break
    case "stopped":
    default:
      out.message = "touchid.enrolStopped"; out.blockedThisBoot = true; break
  }
  if (r.again === "reboot") out.blockedThisBoot = true
  if (r.again === "ipados") out.startSystemFirst = true
  if (code === ENROL_EXIT_UNFINISHED) { out.unfinished = true; out.blockedThisBoot = true; out.message = "touchid.enrolUnfinished" }
  return out
}

// What the step says while the helper runs (an i18n key).
function enrolPhaseText(phase, touch) {
  switch (phase) {
    case "checking":
    case "passcode": return "touchid.enrolChecking"
    case "touch":
      if (touch && touch.taken === false) return "touchid.enrolTouchAgain"
      if (touch && touch.guidance === "lift") return "touchid.enrolLift"
      return "touchid.enrolTouch"
    case "saving":
    case "writing":
    case "confirming": return "touchid.enrolSaving"
    case "done": return "touchid.enrolDone"
  }
  return "touchid.enrolChecking"
}

// "cancel" is honoured only until the last touch is taken.
function canCancelEnrol(phase) {
  return phase === "checking" || phase === "passcode" || phase === "touch" || phase === ""
}

if (typeof module !== "undefined") {
  module.exports = {
    STATES: STATES,
    EXIT_READY: EXIT_READY,
    EXIT_STOPPED: EXIT_STOPPED,
    EXIT_NO_CONSENT: EXIT_NO_CONSENT,
    EXIT_WRONG: EXIT_WRONG,
    EXIT_BUSY: EXIT_BUSY,
    EXIT_NOT_WAITING: EXIT_NOT_WAITING,
    EXIT_HANDOVER_OFF: EXIT_HANDOVER_OFF,
    RECHECK_MS: RECHECK_MS,
    parse: parse,
    parseBackend: parseBackend,
    withSystem: withSystem,
    shared: shared,
    view: view,
    transitional: transitional,
    canSubmit: canSubmit,
    shouldOfferAfterUnlock: shouldOfferAfterUnlock,
    handoverEnabled: handoverEnabled,
    shouldForwardPin: shouldForwardPin,
    handoverFollowUp: handoverFollowUp,
    lockNotice: lockNotice,
    sharedFingerprintProbe: sharedFingerprintProbe,
    parseResult: parseResult,
    exitOutcome: exitOutcome,
    backoffRemaining: backoffRemaining,
    formatDuration: formatDuration,
    keypadAppend: keypadAppend,
    ENROL_EXIT_DONE: ENROL_EXIT_DONE,
    ENROL_EXIT_REFUSED: ENROL_EXIT_REFUSED,
    ENROL_EXIT_WRONG: ENROL_EXIT_WRONG,
    ENROL_EXIT_UNFINISHED: ENROL_EXIT_UNFINISHED,
    ENROL_EXIT_CANCELLED: ENROL_EXIT_CANCELLED,
    canEnrol: canEnrol,
    canSubmitEnrol: canSubmitEnrol,
    enrolInput: enrolInput,
    parseEnrolLine: parseEnrolLine,
    enrolOutcome: enrolOutcome,
    enrolPhaseText: enrolPhaseText,
    canCancelEnrol: canCancelEnrol
  }
}
