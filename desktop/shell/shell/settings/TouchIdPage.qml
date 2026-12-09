import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import "../plugins/lock/TouchIdModel.js" as TouchIdModel

// Touch ID, on a device whose Touch ID is shared with iOS (iPadOS on an iPad;
// omarchy-touchid-backend names the backend): its state, turning it on after
// a restart, adding a finger, and what it unlocks. The passcode is never
// typed here: "Turn On" and "Add a Fingerprint" open the lock's passcode step
// (`omarchy-shell touchid open|enrol`), which keeps the passcode and every
// call that spends an iOS attempt inside the lock plugin. What needs root
// (fingerprint unlock for sudo and polkit) runs in the fingerprint setup's
// terminal, as the menu's entry does. Without a backend the page offers that
// setup alone, unchanged from upstream.
Item {
  id: page

  property var settings: null

  property var backend: TouchIdModel.parseBackend("")
  property bool probed: false
  readonly property bool present: backend.name.length > 0
  readonly property string system: backend.system
  property var touchState: TouchIdModel.parse(null)
  readonly property string viewName: TouchIdModel.view(touchState)
  property bool unlockOn: false
  property bool handoverOff: false
  property bool enrolBlocked: false
  readonly property bool ready: probed

  readonly property string toggles: Quickshell.env("HOME") + "/.local/state/omarchy/toggles"
  readonly property string runtimeDir: (Quickshell.env("XDG_RUNTIME_DIR") || "") + "/omarchy"

  width: parent ? parent.width : 0
  height: column.height

  function t(key) {
    return TouchIdModel.withSystem(Commons.I18n.t(key), page.system)
  }

  function stateText() {
    switch (page.viewName) {
      case "hidden": return page.t("settings.touchIdOff")
      case "starting": return page.t("settings.touchIdStarting")
      case "prompt": return page.t("settings.touchIdNeedsPasscode")
      case "unlocking": return page.t("settings.touchIdTurningOn")
      case "ready": return page.t("settings.touchIdOn")
      case "backoff": return page.t("settings.touchIdWaiting")
      case "noRetry": return page.t("settings.touchIdNoRetry")
      case "failed": return page.t("settings.touchIdFailed")
    }
    return page.t("settings.touchIdUnknown")
  }

  function stateDetail() {
    if (page.viewName === "ready")
      return Commons.I18n.t("settings.touchIdFingers").arg(Commons.I18n.formatNumber(page.touchState.fingers))
    if (page.viewName === "failed" || page.viewName === "unknown") return page.touchState.detail
    if (page.touchState.failedAttempts > 0)
      return Commons.I18n.t("touchid.failedAttempts").arg(Commons.I18n.formatNumber(page.touchState.failedAttempts))
    return ""
  }

  function refresh() {
    if (!backendProbe.running) backendProbe.running = true
    stateFile.reload()
    handoverFile.reload()
    unlockFile.reload()
    blockedFile.reload()
  }

  Process {
    id: backendProbe
    running: true
    command: ["omarchy-touchid-backend"]
    stdout: StdioCollector { id: backendOut; waitForEnd: true }
    onExited: function(exitCode) {
      page.backend = TouchIdModel.parseBackend(exitCode === 0 ? backendOut.text : "")
      page.probed = true
    }
  }

  FileView {
    id: stateFile
    path: page.backend.state
    watchChanges: true
    printErrors: false
    blockAllReads: true
    onFileChanged: reload()
    onLoaded: page.touchState = TouchIdModel.parse(text())
    onLoadFailed: page.touchState = TouchIdModel.parse(null)
  }

  // A transitional state is re-read slowly too, as the lock's watch does.
  Timer {
    interval: TouchIdModel.RECHECK_MS
    repeat: true
    running: page.visible && page.present && (TouchIdModel.transitional(page.touchState) || page.viewName === "prompt")
    onTriggered: page.refresh()
  }

  FileView {
    id: handoverFile
    path: page.toggles + "/touchid-same-pin-off"
    watchChanges: true
    printErrors: false
    onLoaded: page.handoverOff = true
    onLoadFailed: page.handoverOff = false
    onFileChanged: reload()
  }

  // Fingerprint unlock is on where the lock's fingerprint service exists.
  FileView {
    id: unlockFile
    path: "/etc/pam.d/omarchy-lock-fingerprint"
    watchChanges: true
    printErrors: false
    onLoaded: page.unlockOn = true
    onLoadFailed: page.unlockOn = false
    onFileChanged: reload()
  }

  FileView {
    id: blockedFile
    path: page.runtimeDir + "/touchid-enrol-blocked"
    printErrors: false
    onLoaded: page.enrolBlocked = true
    onLoadFailed: page.enrolBlocked = false
  }

  onVisibleChanged: if (visible) refresh()

  Column {
    id: column
    width: page.width
    spacing: Style.space(14)

    SettingsBox {
      settings: page.settings
      width: parent.width
      visible: page.present
      title: "Touch ID"

      SettingsItem {
        settings: page.settings
        first: true
        glyph: "󰈷"
        label: page.stateText()
        detail: page.stateDetail()
        usable: page.viewName !== "failed" && page.viewName !== "unknown"
      }
      SettingsItem {
        settings: page.settings
        visible: page.viewName === "prompt"
        glyph: "󰌾"
        label: page.t("settings.touchIdTurnOn")
        detail: page.t("settings.touchIdTurnOnDetail")
        opens: true
        onActivated: Quickshell.execDetached(["omarchy-shell", "touchid", "open"])
      }
      SettingsItem {
        settings: page.settings
        visible: page.viewName === "ready" && page.backend.enrol.length > 0
        glyph: "󰐕"
        label: page.t("settings.touchIdAdd")
        detail: page.enrolBlocked ? page.t("touchid.enrolRestart") : page.t("settings.touchIdAddDetail")
        usable: !page.enrolBlocked
        opens: true
        onActivated: if (!page.enrolBlocked) Quickshell.execDetached(["omarchy-shell", "touchid", "enrol"])
      }
    }

    SettingsBox {
      settings: page.settings
      width: parent.width
      visible: page.present
      title: page.t("settings.touchIdUseFor")

      SettingsItem {
        settings: page.settings
        first: true
        glyph: "󰍁"
        label: page.t("settings.touchIdUnlock")
        detail: page.t("settings.touchIdUnlockDetail")
        value: page.unlockOn ? Commons.I18n.t("settings.touchIdUnlockOn") : Commons.I18n.t("settings.touchIdUnlockOff")
        opens: true
        // Root's part (PAM for sudo and polkit) asks for the password in the
        // fingerprint setup's terminal.
        onActivated: Quickshell.execDetached(["omarchy-launch-floating-terminal-with-presentation", "omarchy-setup-security-fingerprint"])
      }
      SettingsItem {
        settings: page.settings
        glyph: "󰀁"
        label: page.t("settings.touchIdSamePin")
        detail: page.t("settings.touchIdSamePinDetail")
        isSwitch: true
        switchOn: !page.handoverOff
        onActivated: Quickshell.execDetached(["omarchy-toggle-touchid-same-pin", page.handoverOff ? "on" : "off"])
      }
    }

    Text {
      visible: page.present
      width: parent.width
      wrapMode: Text.WordWrap
      leftPadding: Style.space(2)
      rightPadding: Style.space(2)
      text: page.t("settings.touchIdNote")
      color: page.settings ? page.settings.faint : "gray"
      font.family: Style.font.family
      font.pixelSize: Style.font.bodySmall
    }

    // No Touch ID here: the reader the menu found is set up as upstream does.
    SettingsBox {
      settings: page.settings
      width: parent.width
      visible: page.probed && !page.present

      SettingsItem {
        settings: page.settings
        first: true
        glyph: "󰈷"
        label: Commons.I18n.t("settings.fingerprintSetUp")
        opens: true
        onActivated: Quickshell.execDetached(["omarchy-launch-floating-terminal-with-presentation", "omarchy-setup-security-fingerprint"])
      }
    }
  }
}
