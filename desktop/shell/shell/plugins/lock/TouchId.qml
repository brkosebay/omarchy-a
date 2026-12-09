import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Wayland
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "TouchIdModel.js" as TouchIdModel

// Touch ID shared with iOS (iPadOS on an iPad; the texts name the device's own
// system), part of the lock screen service. Linux uses
// iOS's keybag and fingers, so after every boot Touch ID stays off until
// the iOS passcode is entered once, as iOS itself asks after a restart.
//
// As on iOS there is one entry: the lock screen says that the passcode is
// needed, and the PIN it accepts is handed to the iOS unlock (the
// hand-over, on by default). When that cannot work (the PIN is not the iOS
// passcode, the unlock came while Touch ID was still starting, or the
// hand-over is off), the lock plugin asks for the iOS passcode once, in a
// step drawn like the lock screen.
//
// Every attempt counts against iOS's own failed-passcode counter, so an
// attempt starts only from an explicit "Turn On" press, or from the hand-over
// after the lock screen's PAM check accepted the PIN. Nothing here retries.
// The passcode goes to the helper on stdin only.
Item {
  id: root

  // The session lock is up: the step hides, and nothing is offered.
  property bool screenLocked: false
  // The lock's wallpaper, so the step looks like the lock screen.
  property string backgroundPath: ""
  property string videoPosterPath: ""
  property int backgroundVersion: 0

  // The device's Touch ID backend (omarchy-touchid-backend): its state file
  // and what its system is called. Empty without one: then nothing here shows.
  property var backend: TouchIdModel.parseBackend("")
  readonly property string statePath: backend.state
  readonly property string systemName: backend.system
  readonly property string runtimeDir: (Quickshell.env("XDG_RUNTIME_DIR") || "") + "/omarchy"
  readonly property string offeredMark: runtimeDir + "/touchid-offered"
  readonly property string forwardedMark: runtimeDir + "/touchid-pin-forwarded"
  readonly property string handoverOffFlag: Quickshell.env("HOME") + "/.local/state/omarchy/toggles/touchid-same-pin-off"

  property var sharedState: TouchIdModel.parse(null)
  property double stateReadAtMs: 0
  readonly property string viewName: TouchIdModel.view(sharedState)
  readonly property bool sharedMode: TouchIdModel.shared(sharedState)
  readonly property bool backendPresent: backend.name.length > 0

  property bool sheetOpen: false
  // The step takes keyboard input only once someone chose it: opened from
  // Settings or IPC, or tapped. Opened by itself (about a minute after an
  // early unlock) it must not catch digits and Return meant for another app,
  // which would spend an iOS attempt nobody chose.
  property bool armed: false
  property bool inFlight: false
  property bool lettersMode: false
  property string keypadText: ""
  property string resultMessage: ""
  property bool resultIsError: false
  property int backoffLeft: 0

  // Per boot ($XDG_RUNTIME_DIR is a tmpfs), so a shell restart cannot offer
  // twice or forward the PIN twice.
  property bool offered: false
  property bool forwarded: false
  property bool handoverOffPresent: false
  readonly property bool handoverOn: TouchIdModel.handoverEnabled(handoverOffPresent)
  property bool sessionUnlocked: false
  // The attempt in flight is the hand-over of the screen PIN.
  property bool handoverAttempt: false
  // A failed hand-over is reported with the state file's detail, once read.
  property bool notifyFailedOnRead: false

  // What the lock screen says in shared mode, in place of a fingerprint hint
  // (an i18n key, "" for nothing).
  readonly property string lockNoticeKey: TouchIdModel.lockNotice(sharedState, handoverOn, forwarded)

  // Held only between submit and the helper's start, then cleared.
  property string pendingSecret: ""

  // What the step's passcode does: "unlock" turns Touch ID on for this boot,
  // "enrol" adds a finger to iOS's set (Settings' Add a Fingerprint, or
  // `omarchy-shell touchid enrol`).
  property string mode: "unlock"
  readonly property bool enrolMode: mode === "enrol"
  // The running enrolment: its phase and last touch, then its RESULT line.
  property string enrolPhase: ""
  property var enrolTouch: null
  property var enrolResult: null
  property bool enrolFinished: false
  // After a wrong passcode, a stop or a cancel the backend takes no other
  // enrolment before a restart; per boot, so a shell restart keeps it.
  readonly property string enrolBlockedMark: runtimeDir + "/touchid-enrol-blocked"
  property bool enrolBlocked: false
  readonly property bool enrolAvailable: TouchIdModel.canEnrol(sharedState, backend, enrolBlocked)
  // The passcode field and keypad are shown.
  readonly property bool asking: enrolMode ? (enrolAvailable && !inFlight && !enrolFinished) : viewName === "prompt"

  // A text of this plugin, with the device's system named where it says %1.
  function t(key) {
    return TouchIdModel.withSystem(I18n.t(key), systemName)
  }

  function applyStateText(text) {
    sharedState = TouchIdModel.parse(text)
    stateReadAtMs = Date.now()
    backoffLeft = TouchIdModel.backoffRemaining(sharedState, stateReadAtMs, stateReadAtMs)
    if (viewName === "ready" && sheetOpen && !inFlight && !enrolMode) closeTimer.restart()
    if (notifyFailedOnRead) {
      notifyFailedOnRead = false
      notify(root.t("touchid.notifyFailed"), viewName === "failed" ? sharedState.detail : "", true)
    }
    maybeOffer()
  }

  function reread() {
    // A reader whose driver came up after the shell started.
    if (!backendPresent && !backendProbe.running) backendProbe.running = true
    stateFile.reload()
    handoverOffFile.reload()
  }

  // armNow: a person asked for it (Settings, IPC); otherwise the first tap
  // arms it. stepMode: "enrol" to add a finger, else the unlock. A running
  // enrolment keeps its step.
  function open(armNow, stepMode) {
    reread()
    if (!(inFlight && enrolMode)) {
      mode = stepMode === "enrol" ? "enrol" : "unlock"
      enrolFinished = false
      resultMessage = ""
      resultIsError = false
    }
    armed = armNow === true
    sheetOpen = true
    Qt.callLater(focusEntry)
  }

  function arm() {
    if (armed) return
    armed = true
    Qt.callLater(focusEntry)
  }

  function close() {
    // A running enrolment is cancelled (while it still can be), not hidden.
    if (enrolMode && inFlight) {
      cancelEnrol()
      return
    }
    sheetOpen = false
    armed = false
    keypadText = ""
    lettersInput.text = ""
    lettersMode = false
  }

  function focusEntry() {
    if (!sheetOpen || !armed) return
    if (lettersMode) lettersInput.forceActiveFocus()
    else keyCatcher.forceActiveFocus()
  }

  function mark(path) {
    Quickshell.execDetached(["sh", "-c", "mkdir -p \"${1%/*}\" && : > \"$1\"", "sh", path])
  }

  // The first successful session unlock of a boot, from the lock screen.
  function noteSessionUnlocked() {
    sessionUnlocked = true
    maybeOffer()
  }

  // Offered once per boot, once the session is unlocked and the service asks
  // for the passcode, wherever in that order the two happen: after an unlock
  // that could not hand the PIN over, the step asks once Touch ID is ready
  // for the passcode.
  function maybeOffer() {
    if (!sessionUnlocked || screenLocked || inFlight || sheetOpen) return
    if (!TouchIdModel.shouldOfferAfterUnlock(sharedState, offered)) return
    offered = true
    mark(offeredMark)
    open()
  }

  // The lock screen calls this only inside PAM's success branch, with the PIN
  // PAM just accepted. Returns true when the PIN went to the helper. In any
  // other state nothing is kept: the PIN is dropped with the caller's copy.
  function forwardScreenPin(secret) {
    var go = TouchIdModel.shouldForwardPin({
      optIn: handoverOn,
      pamSucceeded: true,
      state: sharedState,
      alreadyForwarded: forwarded,
      inFlight: inFlight,
      secret: secret
    })
    if (!go) return false
    // Marked before the attempt, so a crash mid-way cannot send it again.
    forwarded = true
    mark(forwardedMark)
    handoverAttempt = true
    notify(root.t("touchid.unlocking"), "", false)
    startAttempt(secret)
    return true
  }

  function submitFromSheet() {
    var secret = lettersMode ? lettersInput.text : keypadText
    keypadText = ""
    lettersInput.text = ""
    if (enrolMode) {
      if (armed) startEnrol(secret)
      return
    }
    if (!armed || !TouchIdModel.canSubmit(sharedState, inFlight, secret)) return
    handoverAttempt = false
    startAttempt(secret)
  }

  function startAttempt(secret) {
    if (inFlight || unlockProc.running) return
    inFlight = true
    resultMessage = ""
    resultIsError = false
    pendingSecret = String(secret)
    unlockProc.command = handoverAttempt ? ["omarchy-touchid-unlock", "--handover"] : ["omarchy-touchid-unlock"]
    unlockProc.running = true
  }

  // An enrolment: the passcode and a newline go to the helper's stdin once it
  // runs; stdin stays open for "cancel". One try: a wrong passcode closes
  // enrolment until a restart.
  function startEnrol(secret) {
    if (inFlight || enrolProc.running || unlockProc.running) return
    if (!TouchIdModel.canSubmitEnrol(sharedState, backend, enrolBlocked, inFlight, secret)) return
    var input = TouchIdModel.enrolInput(secret)
    if (input.length === 0) return
    inFlight = true
    enrolPhase = "checking"
    enrolTouch = null
    enrolResult = null
    resultMessage = ""
    resultIsError = false
    pendingSecret = input
    enrolProc.running = true
  }

  function cancelEnrol() {
    if (!enrolProc.running || !TouchIdModel.canCancelEnrol(enrolPhase)) return
    enrolProc.write("cancel\n")
  }

  function handleEnrolLine(line) {
    var e = TouchIdModel.parseEnrolLine(line)
    if (!e) return
    if (e.kind === "phase") enrolPhase = e.phase
    else if (e.kind === "touch") { enrolPhase = "touch"; enrolTouch = e }
    else if (e.kind === "result") enrolResult = e
  }

  function finishEnrol(exitCode) {
    inFlight = false
    pendingSecret = ""
    enrolFinished = true
    var out = TouchIdModel.enrolOutcome(exitCode, enrolResult)
    if (out.blockedThisBoot) {
      enrolBlocked = true
      mark(enrolBlockedMark)
    }
    var text = root.t(out.message)
    if (out.startSystemFirst && !out.unfinished) text += " " + root.t("touchid.enrolStartSystem")
    if (out.error && out.detail.length > 0 && !out.unfinished) text += " (" + out.detail + ")"
    // Shown in the step even when it was closed meanwhile.
    if (!sheetOpen && !screenLocked) { sheetOpen = true; armed = true }
    resultMessage = text
    resultIsError = out.error
    // The write of iOS's files did not finish: that must not be missed.
    if (out.unfinished) notify(root.t("touchid.enrolUnfinishedTitle"), root.t("touchid.enrolUnfinished"), true)
    enrolPhase = ""
    enrolTouch = null
    reread()
  }

  function finishAttempt(exitCode, output) {
    var wasHandover = handoverAttempt
    handoverAttempt = false
    inFlight = false
    pendingSecret = ""
    var outcome = TouchIdModel.exitOutcome(exitCode)
    var result = TouchIdModel.parseResult(output)
    if (result && result.state === "backoff") backoffLeft = result.backoffSeconds
    if (wasHandover) finishHandover(outcome)
    else showStepResult(outcome)
    reread()
  }

  // After the hand-over the desktop is already unlocked: the result is a
  // notification, except a wrong passcode, which opens the step at once.
  // omarchy-touchid-unlock --handover has already turned the hand-over off.
  function finishHandover(outcome) {
    var follow = TouchIdModel.handoverFollowUp(outcome)
    if (follow.disableHandover) handoverOffPresent = true
    if (follow.notify === "failed") notifyFailedOnRead = true
    else if (follow.notify.length > 0) notify(root.t(follow.notify), "", false)
    if (follow.openStep) {
      // Locked again meanwhile: maybeOffer opens it after the next unlock.
      if (screenLocked) return
      offered = true
      mark(offeredMark)
      open()
      resultMessage = root.t(follow.message)
      resultIsError = true
    } else if (follow.offered) {
      offered = true
      mark(offeredMark)
    }
  }

  function showStepResult(outcome) {
    // The step may have been closed while the helper ran; the result is
    // shown when it is opened (open() clears an older message first).
    if (outcome !== "ready" && outcome !== "busy" && !sheetOpen) open()
    if (outcome === "ready") {
      resultMessage = root.t("touchid.turnedOn")
      resultIsError = false
    } else if (outcome === "wrong") {
      resultMessage = root.t("touchid.wrongPasscode")
      resultIsError = true
    } else if (outcome === "busy") {
      resultMessage = root.t("touchid.busy")
      resultIsError = true
    } else if (outcome === "notWaiting") {
      resultMessage = root.t("touchid.notWaiting")
      resultIsError = true
    } else if (outcome === "noConsent") {
      resultMessage = root.t("touchid.noConsent")
      resultIsError = true
    } else {
      resultMessage = root.t("touchid.stopped")
      resultIsError = true
    }
  }

  // One notification for the hand-over, updated in place (replaces_id):
  // "Turning on Touch ID…", then the result. A failure is critical, so it
  // gets through Do Not Disturb. Never carries a passcode.
  property string notificationId: ""
  property var queuedNotification: null

  function notify(summary, body, critical) {
    var n = { summary: String(summary), body: String(body || ""), critical: critical === true }
    if (notifyProc.running) {
      queuedNotification = n
      return
    }
    var command = ["notify-send", "-p"]
    if (/^[0-9]+$/.test(notificationId)) command.push("-r", notificationId)
    if (n.critical) command.push("-u", "critical")
    command.push(n.summary)
    if (n.body.length > 0) command.push(n.body)
    notifyProc.command = command
    notifyProc.running = true
  }

  // The lock's fingerprint offer in shared mode, from the state file
  // ("yes"/"no", as FingerprintModel.classifyProbe answers).
  function fingerprintStatus(pamConfigured) {
    return TouchIdModel.sharedFingerprintProbe(sharedState, pamConfigured)
  }

  function statusLine() {
    if (enrolMode) {
      if (inFlight) {
        var key = TouchIdModel.enrolPhaseText(enrolPhase, enrolTouch)
        return enrolTouch && enrolPhase === "touch" && enrolTouch.of > 0
          ? root.t(key) + " " + I18n.t("touchid.enrolCount").arg(I18n.formatNumber(enrolTouch.n)).arg(I18n.formatNumber(enrolTouch.of))
          : root.t(key)
      }
      if (enrolFinished) return ""
      if (enrolAvailable) return root.t("touchid.enrolEnterPasscode")
      if (enrolBlocked) return root.t("touchid.enrolRestart")
      if (viewName === "ready") return root.t("touchid.enrolUnsupported")
      return root.t("touchid.enrolNotReady")
    }
    switch (viewName) {
      case "starting": return root.t("touchid.starting")
      case "prompt": return root.t("touchid.enterPasscode")
      case "unlocking": return root.t("touchid.unlocking")
      case "backoff": return root.t("touchid.backoff").replace("%2", TouchIdModel.formatDuration(backoffLeft))
      case "noRetry": return root.t("touchid.noRetry")
      case "failed": return root.t("touchid.failed")
      case "ready": return root.t("touchid.ready")
      case "unknown": return root.t("touchid.unknown")
    }
    return ""
  }

  FileView {
    id: stateFile
    path: root.statePath
    watchChanges: true
    printErrors: false
    blockAllReads: true
    onFileChanged: reload()
    onLoaded: root.applyStateText(text())
    onLoadFailed: root.applyStateText(null)
  }

  // File events miss a file that appears later or is replaced by a rename,
  // so transitional states (and a missing file on a device with a backend
  // reader) are also re-read, slowly.
  Timer {
    interval: TouchIdModel.RECHECK_MS
    repeat: true
    running: TouchIdModel.transitional(root.sharedState) || root.sheetOpen || root.inFlight
      || (root.backendPresent && !root.sharedMode)
    onTriggered: root.reread()
  }

  Timer {
    interval: 1000
    repeat: true
    running: root.viewName === "backoff" && root.sheetOpen
    onTriggered: root.backoffLeft = TouchIdModel.backoffRemaining(root.sharedState, root.stateReadAtMs, Date.now())
  }

  Timer {
    id: closeTimer
    interval: 1500
    repeat: false
    onTriggered: root.close()
  }

  Process {
    id: backendProbe
    command: ["omarchy-touchid-backend"]
    stdout: StdioCollector { id: backendOut; waitForEnd: true }
    onExited: function(exitCode) { root.backend = TouchIdModel.parseBackend(exitCode === 0 ? backendOut.text : "") }
  }

  FileView {
    path: root.offeredMark
    printErrors: false
    onLoaded: root.offered = true
  }

  FileView {
    path: root.forwardedMark
    printErrors: false
    onLoaded: root.forwarded = true
  }

  FileView {
    id: handoverOffFile
    path: root.handoverOffFlag
    watchChanges: true
    printErrors: false
    onLoaded: root.handoverOffPresent = true
    onLoadFailed: root.handoverOffPresent = false
    onFileChanged: reload()
  }

  FileView {
    path: root.enrolBlockedMark
    printErrors: false
    onLoaded: root.enrolBlocked = true
  }

  // An enrolment: stdout line by line (ENROL and RESULT lines), stdin kept
  // open after the passcode for "cancel".
  Process {
    id: enrolProc
    command: ["omarchy-touchid-enrol"]
    stdinEnabled: true
    stdout: SplitParser { onRead: function(line) { root.handleEnrolLine(line) } }
    onStarted: {
      write(root.pendingSecret)
      root.pendingSecret = ""
    }
    onExited: function(exitCode) { root.finishEnrol(exitCode) }
  }

  Process {
    id: notifyProc
    stdout: StdioCollector { id: notifyOut; waitForEnd: true }
    onExited: {
      var id = notifyOut.text.trim()
      if (/^[0-9]+$/.test(id)) root.notificationId = id
      var next = root.queuedNotification
      root.queuedNotification = null
      if (next) root.notify(next.summary, next.body, next.critical)
    }
  }

  // The passcode is written to stdin once the process runs, then stdin is
  // closed: no newline, no argument, no environment variable.
  Process {
    id: unlockProc
    command: ["omarchy-touchid-unlock"]
    stdinEnabled: true
    stdout: StdioCollector { id: unlockOut; waitForEnd: true }
    onStarted: {
      write(root.pendingSecret)
      root.pendingSecret = ""
      stdinEnabled = false
    }
    onExited: function(exitCode) {
      stdinEnabled = true
      root.finishAttempt(exitCode, unlockOut.text)
    }
  }

  // The passcode step: drawn like the lock screen (its wallpaper, scrim,
  // colours and keypad), full screen, dismissable with "Not Now" or Escape.
  PanelWindow {
    id: sheet
    Binding { target: sheet.contentItem; property: "LayoutMirroring.enabled"; value: Commons.I18n.rightToLeft }
    Binding { target: sheet.contentItem; property: "LayoutMirroring.childrenInherit"; value: true }

    visible: root.sheetOpen && !root.screenLocked
    anchors { top: true; bottom: true; left: true; right: true }
    color: "transparent"
    WlrLayershell.namespace: "omarchy-touchid"
    // Touch mode: Top, as the shell's panels, so the on-screen keyboard (for
    // "Use Letters") is not drawn under it.
    WlrLayershell.layer: Quickshell.env("OMARCHY_TOUCH_MODE") === "1" ? WlrLayer.Top : WlrLayer.Overlay
    WlrLayershell.keyboardFocus: root.armed ? WlrKeyboardFocus.Exclusive : WlrKeyboardFocus.None
    exclusionMode: ExclusionMode.Ignore

    readonly property bool phone: Math.min(width, height) < 600
    readonly property bool gpu: Quickshell.env("QT_QUICK_BACKEND") !== "software"

    Rectangle {
      anchors.fill: parent
      color: Commons.Color.background

      BackgroundMedia {
        anchors.fill: parent
        path: sheet.visible ? (Util.isVideoPath(root.backgroundPath) ? root.videoPosterPath : root.backgroundPath) : ""
        version: root.backgroundVersion
        cached: true
        constrainDecode: true
        decodeSize: Qt.size(width, height)
      }

      // The lock's scrim (LockView.qml).
      Rectangle {
        anchors.fill: parent
        readonly property color scrim: Commons.Color.lock.scrim
        readonly property bool darkTheme: (0.2126 * scrim.r + 0.7152 * scrim.g + 0.0722 * scrim.b) < 0.5
        color: darkTheme ? Qt.rgba(scrim.r * 0.42, scrim.g * 0.42, scrim.b * 0.42, scrim.a) : scrim
      }

      // A tap arms the step; taps outside the controls never dismiss it.
      MouseArea {
        anchors.fill: parent
        onClicked: root.arm()
      }

      Item {
        id: keyCatcher
        anchors.fill: parent
        focus: true
        Keys.onPressed: function(event) {
          if (!root.armed) return
          if (event.key === Qt.Key_Escape) {
            root.close()
          } else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
            root.submitFromSheet()
          } else if (event.key === Qt.Key_Backspace) {
            root.keypadText = root.keypadText.slice(0, -1)
          } else if (event.text.length === 1 && /[0-9]/.test(event.text)) {
            root.keypadText = TouchIdModel.keypadAppend(root.keypadText, event.text)
          } else {
            return
          }
          event.accepted = true
        }
      }

      Column {
        id: content
        anchors.centerIn: parent
        width: Math.min(Style.space(sheet.phone ? 306 : 372), Math.max(1, parent.width - Style.space(32)))
        spacing: Style.space(sheet.phone ? 10 : 14)

        Text {
          anchors.horizontalCenter: parent.horizontalCenter
          textFormat: Text.PlainText
          text: "󰈷"
          color: Commons.Color.lock.text
          font.family: Style.font.family
          font.pixelSize: Style.space(sheet.phone ? 32 : 40)
        }

        Text {
          width: parent.width
          horizontalAlignment: Text.AlignHCenter
          textFormat: Text.PlainText
          wrapMode: Text.WordWrap
          text: root.enrolMode ? root.t("touchid.enrolTitle") : root.t("touchid.title")
          color: Commons.Color.lock.text
          font.family: Style.font.family
          font.pixelSize: Style.font.heading
          font.bold: true
        }

        Text {
          width: parent.width
          horizontalAlignment: Text.AlignHCenter
          textFormat: Text.PlainText
          wrapMode: Text.WordWrap
          text: root.statusLine()
          color: Commons.Color.lock.text
          font.family: Style.font.family
          font.pixelSize: Style.font.body
        }

        Text {
          width: parent.width
          visible: !root.enrolMode && root.viewName === "failed" && root.sharedState.detail.length > 0
          horizontalAlignment: Text.AlignHCenter
          textFormat: Text.PlainText
          wrapMode: Text.WordWrap
          text: root.sharedState.detail
          color: Commons.Color.urgent
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
        }

        Text {
          width: parent.width
          visible: root.resultMessage.length > 0
          horizontalAlignment: Text.AlignHCenter
          textFormat: Text.PlainText
          wrapMode: Text.WordWrap
          text: root.resultMessage
          color: root.resultIsError ? Commons.Color.urgent : Commons.Color.lock.text
          font.family: Style.font.family
          font.pixelSize: Style.font.body
          font.bold: root.resultIsError
        }

        Text {
          width: parent.width
          visible: root.enrolMode ? root.asking
            : (root.viewName === "prompt" || root.viewName === "noRetry" || root.viewName === "backoff")
          horizontalAlignment: Text.AlignHCenter
          textFormat: Text.PlainText
          wrapMode: Text.WordWrap
          text: (root.sharedState.failedAttempts > 0
                 ? I18n.t("touchid.failedAttempts").arg(I18n.formatNumber(root.sharedState.failedAttempts)) + " "
                 : "") + root.t("touchid.sharedAttempts")
          color: root.sharedState.failedAttempts > 0 ? Commons.Color.urgent : Commons.Color.lock.placeholder
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
        }

        // An enrolment's touches: how far it got.
        Rectangle {
          width: parent.width
          height: Style.space(6)
          radius: height / 2
          visible: root.enrolMode && root.inFlight && root.enrolPhase === "touch"
          color: Util.alpha(Commons.Color.lock.text, 0.18)
          Rectangle {
            width: parent.width * Math.max(0, Math.min(100, root.enrolTouch ? root.enrolTouch.percent : 0)) / 100
            height: parent.height
            radius: parent.radius
            color: Commons.Color.lock.text
          }
        }

        // The entered digits as dots, in the lock's field; nothing of the
        // passcode itself.
        BorderSurface {
          width: parent.width
          height: Style.space(sheet.phone ? 52 : 60)
          visible: root.asking
          color: Commons.Color.lock.background
          borderSpec: Border.surfaceSpec("lock", "border-active", Commons.Color.lock.borderActive, 3, "border-alpha")
          radius: Style.cornerRadius
          clip: true

          Text {
            anchors.fill: parent
            visible: !root.lettersMode
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            textFormat: Text.PlainText
            text: root.keypadText.length > 0 ? "●".repeat(root.keypadText.length) : root.t("touchid.passcodePlaceholder")
            color: root.keypadText.length > 0 ? Commons.Color.lock.text : Commons.Color.lock.placeholder
            font.family: Style.font.family
            font.pixelSize: Style.space(sheet.phone ? 16 : 18)
          }

          TextInput {
            id: lettersInput
            anchors.fill: parent
            anchors.leftMargin: Style.space(18)
            anchors.rightMargin: Style.space(18)
            visible: root.lettersMode
            horizontalAlignment: TextInput.AlignHCenter
            verticalAlignment: TextInput.AlignVCenter
            echoMode: TextInput.Password
            passwordCharacter: "●"
            passwordMaskDelay: 0
            // No clipboard: the passcode cannot be copied out of the field.
            persistentSelection: false
            selectByMouse: false
            inputMethodHints: Qt.ImhSensitiveData | Qt.ImhNoPredictiveText | Qt.ImhNoAutoUppercase | Qt.ImhHiddenText
            color: Commons.Color.lock.text
            selectionColor: Commons.Color.lock.selection
            font.family: Style.font.family
            font.pixelSize: Style.space(sheet.phone ? 16 : 18)
            readOnly: root.inFlight || !root.armed
            onAccepted: root.submitFromSheet()
            Keys.onPressed: function(event) {
              if (event.key === Qt.Key_Escape) { root.close(); event.accepted = true }
              else if (event.matches(StandardKey.Copy) || event.matches(StandardKey.Cut)) event.accepted = true
            }
          }
        }

        // The lock's keypad: bare digits, a faint square when pressed.
        Grid {
          id: keypad
          visible: root.asking && !root.lettersMode
          anchors.horizontalCenter: parent.horizontalCenter
          columns: 3
          rowSpacing: Style.space(sheet.phone ? 8 : 10)
          columnSpacing: Style.space(sheet.phone ? 16 : 20)
          Repeater {
            model: ["1", "2", "3", "4", "5", "6", "7", "8", "9", "", "0", "⌫"]
            Item {
              id: key
              required property string modelData
              width: Style.space(sheet.phone ? 72 : 80)
              height: Style.space(sheet.phone ? 48 : 56)
              opacity: modelData === "" ? 0 : (root.inFlight ? 0.55 : 1)
              Rectangle {
                anchors.fill: parent
                radius: Style.cornerRadius
                visible: keyMouse.pressed
                color: Util.alpha(Commons.Color.lock.text, 0.12)
              }
              Text {
                anchors.centerIn: parent
                textFormat: Text.PlainText
                text: key.modelData === "⌫" ? "󰭜" : key.modelData
                color: Commons.Color.lock.text
                font.family: Style.font.family
                font.pixelSize: Style.space(sheet.phone ? 24 : 26)
              }
              MouseArea {
                id: keyMouse
                anchors.fill: parent
                enabled: key.modelData !== "" && !root.inFlight
                onClicked: {
                  root.arm()
                  if (key.modelData === "⌫") root.keypadText = root.keypadText.slice(0, -1)
                  else root.keypadText = TouchIdModel.keypadAppend(root.keypadText, key.modelData)
                  keyCatcher.forceActiveFocus()
                }
              }
            }
          }
        }

        Row {
          anchors.horizontalCenter: parent.horizontalCenter
          spacing: Style.space(8)

          Button {
            visible: root.asking
            foreground: Commons.Color.lock.text
            text: root.lettersMode ? root.t("touchid.useNumbers") : root.t("touchid.useLetters")
            onClicked: {
              root.arm()
              root.lettersMode = !root.lettersMode
              root.keypadText = ""
              lettersInput.text = ""
              Qt.callLater(root.focusEntry)
            }
          }
          // An enrolment cannot be left while it runs: until the last touch
          // it can be cancelled, after that it finishes by itself.
          Button {
            visible: !(root.enrolMode && root.inFlight)
            foreground: Commons.Color.lock.text
            text: root.asking ? root.t("touchid.notNow") : root.t("touchid.close")
            onClicked: root.close()
          }
          Button {
            visible: root.enrolMode && root.inFlight && TouchIdModel.canCancelEnrol(root.enrolPhase)
            foreground: Commons.Color.lock.text
            text: root.t("touchid.enrolCancel")
            onClicked: root.cancelEnrol()
          }
          Button {
            visible: root.asking || (!root.enrolMode && root.viewName === "prompt")
            bordered: true
            foreground: Commons.Color.lock.text
            text: root.inFlight ? root.t("touchid.checking") : (root.enrolMode ? root.t("touchid.enrolAdd") : root.t("touchid.turnOn"))
            onClicked: {
              root.arm()
              root.submitFromSheet()
            }
          }
        }
      }
    }
  }

  // An unlock reported while the lock was still clearing is offered now.
  onScreenLockedChanged: maybeOffer()

  Component.onCompleted: backendProbe.running = true

  ShellIpc {
    target: "touchid"

    // Opens the passcode step. The passcode is never accepted over IPC: IPC
    // arguments are visible in argv.
    function open(): string {
      root.open(true)
      return "ok"
    }

    // Opens the step to add a finger (it asks for the passcode itself).
    function enrol(): string {
      root.open(true, "enrol")
      return "ok"
    }

    function status(): string {
      return JSON.stringify({
        state: root.sharedState.state,
        view: root.viewName,
        failedAttempts: root.sharedState.failedAttempts,
        fingers: root.sharedState.fingers,
        inFlight: root.inFlight,
        offered: root.offered,
        forwarded: root.forwarded,
        handover: root.handoverOn,
        lockNotice: root.lockNoticeKey,
        backend: root.backend.name,
        system: root.systemName,
        canEnrol: root.enrolAvailable,
        enrolBlocked: root.enrolBlocked,
        enrolPhase: root.enrolPhase
      })
    }
  }
}
