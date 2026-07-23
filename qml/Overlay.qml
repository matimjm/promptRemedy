import QtQuick
import QtQuick.Controls
import QtQuick.Effects
import QtQuick.Layouts
import QtQuick.Window
import AppTheme 1.0
import "parts"

/*
 * The Wait-Time Optimizer companion card.
 *
 * The shell holds no business state. It binds to `bridge` properties/signals
 * and reports raw interactions through `bridge` slots; everything about
 * sessions, orchestration, memory and the gateway stays in Python.
 *
 * There are no tabs. Which view is on screen is *derived* from the phase and
 * the live question, never assigned:
 *
 *     settings  <- the user explicitly asked for it (tray / gear)
 *     question  <- a live MCQ exists
 *     prep      <- PREPARING
 *     done      <- DONE
 *     run       <- everything else
 *
 * That ordering is the point. A question arriving clears `settingsMode` and
 * `userHidden`, so a live question can never be stranded behind another screen
 * waiting out the orchestrator's 300 s answer timeout -- the previous tabbed
 * shell could, and did, in two separate ways.
 */
ApplicationWindow {
    id: overlay

    // -- Window lifecycle ----------------------------------------------------
    property bool panelOpen: false      // summoned from the tray
    property bool userHidden: false     // dismissed to the tray by the user
    property bool doneLinger: false     // brief hold after a session finishes
    property bool settingsMode: false   // Settings requested explicitly
    property bool pinned: true

    readonly property bool sessionActive: bridge.sessionPhase !== "IDLE"
    readonly property bool hasQuestion: !!(session.currentQuestion
        && session.currentQuestion.kind === "mcq")

    readonly property string view: {
        if (overlay.settingsMode)
            return "settings"
        if (overlay.hasQuestion)
            return "question"
        if (bridge.sessionPhase === "PREPARING")
            return "prep"
        if (bridge.sessionPhase === "DONE")
            return "done"
        return "run"
    }

    function hideToTray() {
        overlay.userHidden = true
        overlay.panelOpen = false
        overlay.settingsMode = false
    }

    function openSettings() {
        overlay.settingsMode = true
        bridge.refreshApiKeyStatuses()
        bridge.refreshProviderProfiles()
        bridge.refreshBudget()
        bridge.refreshWorkspaceEgress()
    }

    // -- Geometry ------------------------------------------------------------
    width: (overlay.view === "settings"
        ? Theme.cardWidthSettings
        : Theme.cardWidth) + Theme.shadowMargin * 2
    height: card.height + Theme.shadowMargin * 2

    // Centred, a little above dead centre: the card is a focal object, not a
    // corner overlay.
    x: Math.round((Screen.width - width) / 2)
    y: Math.round((Screen.height - height) / 2.3)

    visible: (sessionActive || panelOpen || doneLinger) && !userHidden
    color: "transparent"
    title: "Wait-Time Optimizer"
    flags: Qt.FramelessWindowHint | Qt.Tool
        | (overlay.pinned ? Qt.WindowStaysOnTopHint : 0)

    Behavior on width {
        NumberAnimation { duration: Theme.durBase; easing.type: Theme.easing }
    }
    Behavior on height {
        NumberAnimation { duration: Theme.durBase; easing.type: Theme.easing }
    }

    QtObject {
        id: session
        property var currentQuestion: ({})
        // Presentation-only counter: how many questions this session has shown.
        // Not business state -- it is reset by the phase machine, never read
        // back by Python, and exists so the user knows whether to engage.
        property int asked: 0
    }

    // -- Backend -> shell ----------------------------------------------------
    Connections {
        target: bridge

        // Tab/view selection is driven by the question payload, not the phase:
        // the ASKING phase signal always lands before onQuestionPayload, so
        // deciding on phase alone would use the previous question's kind.
        function onQuestionPayload(q) {
            session.currentQuestion = q
            if (q && q.kind) {
                // A live question is the app's primary event. It clears both
                // suppressors so it cannot be stranded on a hidden window or
                // behind Settings until the answer timeout fails the session.
                overlay.userHidden = false
                overlay.settingsMode = false
                session.asked += 1
            }
        }

        function onRunStatusChanged(s) {
            statusView.runState = s
        }

        function onSessionPhaseChanged(p) {
            if (p === "CAPTURING")
                commitFlash.restart()
            // A fresh wait always pops the panel back up, cancelling any
            // lingering "done" hold or manual dismissal.
            if (p === "WAITING" || p === "PREPARING") {
                overlay.userHidden = false
                overlay.doneLinger = false
            }
            if (p === "PREPARING")
                session.asked = 0
            if (p === "DONE") {
                overlay.doneLinger = true
                doneLingerTimer.restart()
            }
            if (p === "DONE" || p === "IDLE")
                session.currentQuestion = ({})
        }

        function onProfileSnapshotCreated(version) {
            toast.show("profile v" + version + " saved", Theme.ink)
        }
        function onKeyInvalid(provider, reason) {
            toast.show(provider + ": " + reason, Theme.bad)
        }
        function onKeyStored(provider) {
            toast.show(provider + ": key saved", Theme.ok)
        }

        function onPanelRequested(mode) {
            overlay.userHidden = false
            overlay.panelOpen = true
            if (mode === "settings")
                overlay.openSettings()
        }
        function onPanelHidden() {
            overlay.panelOpen = false
        }
    }

    Timer {
        id: doneLingerTimer
        interval: 2500
        onTriggered: overlay.doneLinger = false
    }

    // Drives the accent pulse acknowledging a committed answer. `running` is
    // false at rest, so an idle card schedules no timer wakeups.
    Timer {
        id: commitFlash
        interval: 180
        property bool active: running
    }

    // -- Keyboard ------------------------------------------------------------
    // The card must be answerable without reaching for the mouse. These are
    // window-level so they work the moment the card takes focus.
    Shortcut {
        sequences: ["Escape"]
        onActivated: overlay.hideToTray()
    }
    Shortcut {
        sequences: ["S"]
        enabled: overlay.view === "question"
        onActivated: questionView.skip()
    }
    Shortcut {
        sequences: ["Return", "Enter"]
        enabled: overlay.view === "question" && questionView.canConfirm
        onActivated: questionView.confirm()
    }
    Repeater {
        model: 5
        delegate: Shortcut {
            required property int index
            sequence: String(index + 1)
            enabled: overlay.view === "question"
            onActivated: questionView.toggleIndex(index)
        }
    }

    // -- The card ------------------------------------------------------------
    // The shadow is a sibling drawn behind the card, not `layer.effect` on the
    // card itself. Layering rasterises the card into a texture and re-runs the
    // blur every frame its contents change, so any animation inside the card
    // paid for a full-window blur pass. RectangularShadow (Qt 6.11) draws the
    // shape directly and is unaffected by what the card contains.
    RectangularShadow {
        anchors.fill: card
        radius: card.radius
        blur: 26
        spread: 0
        offset.y: 8
        color: "#B3000000"
    }

    Rectangle {
        id: card
        objectName: "card"
        x: Theme.shadowMargin
        y: Theme.shadowMargin
        width: overlay.width - Theme.shadowMargin * 2
        // Height follows content, capped so Settings scrolls instead of growing
        // past the screen. Width is fixed by the window, so there is no loop.
        height: Math.min(content.implicitHeight, Theme.cardHeightSettings)

        radius: Theme.radiusCard
        color: Theme.base
        border.width: 1
        border.color: commitFlash.running ? Theme.accent : Theme.line
        clip: true

        Behavior on border.color {
            ColorAnimation { duration: Theme.durBase; easing.type: Theme.easing }
        }

        ColumnLayout {
            id: content
            width: parent.width
            spacing: 0

            CardHeader {
                Layout.fillWidth: true
                pinned: overlay.pinned
                showEnd: bridge.sessionPhase !== "IDLE"
                    && bridge.sessionPhase !== "DONE"
                settingsActive: overlay.settingsMode
                onEndRequested: bridge.endWaitSession()
                onPinToggled: function (value) { overlay.pinned = value }
                onSettingsRequested: {
                    if (overlay.settingsMode)
                        overlay.settingsMode = false
                    else
                        overlay.openSettings()
                }
                onHideRequested: overlay.hideToTray()
                onCloseRequested: {
                    // With a tray, closing hides to it. Without one there is no
                    // way to bring the window back, so it must actually quit.
                    if (bridge.trayAvailable)
                        overlay.hideToTray()
                    else
                        Qt.quit()
                }
                onDragStarted: overlay.startSystemMove()
            }

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 1
                color: Theme.line
            }

            // One-time privacy disclosure. Deliberately not modal: it must
            // never compete with a live question for the click.
            ConsentBanner {
                Layout.fillWidth: true
                visible: !bridge.workspaceEgressDecided
                    && overlay.view !== "settings"
                onDecided: function (share) { bridge.setWorkspaceEgress(share) }
            }

            // -- The single stage --------------------------------------------
            StackLayout {
                Layout.fillWidth: true
                Layout.preferredHeight: currentIndex >= 0
                    ? Math.max(itemAt(currentIndex).implicitHeight, 1)
                    : 1
                currentIndex: {
                    switch (overlay.view) {
                    case "question": return 0
                    case "settings": return 2
                    default: return 1
                    }
                }

                QuestionView {
                    id: questionView
                    objectName: "questionView"
                    question: session.currentQuestion
                    ordinal: session.asked
                    committed: commitFlash.running
                    onConfirmed: function (qid, ids) { bridge.mcqSelected(qid, ids) }
                    onSkipped: function (qid) { bridge.questionSkipped(qid) }
                }

                StatusView {
                    id: statusView
                    objectName: "statusView"
                    mode: overlay.view          // "prep" | "run" | "done"
                    statusText: bridge.runStatusText
                    prepText: bridge.prepStatus
                    questionsReady: bridge.prepQuestionsReady
                }

                SettingsView {
                    id: settingsView
                    objectName: "settingsView"
                    maxHeight: Theme.cardHeightSettings - 100
                }
            }
        }

        Toast { id: toast; anchors.horizontalCenter: parent.horizontalCenter
                anchors.bottom: parent.bottom; anchors.bottomMargin: Theme.s5 }
    }

    // -- Arrival -------------------------------------------------------------
    // The card scales and fades in rather than blinking into existence. This is
    // the single most legible signal that the app is a deliberate product.
    onVisibleChanged: if (visible) enterAnim.restart()

    NumberAnimation {
        id: enterAnim
        target: card
        property: "scale"
        from: 0.965
        to: 1.0
        duration: Theme.durEnter
        easing.type: Theme.easing
    }
    NumberAnimation {
        id: enterFade
        target: card
        property: "opacity"
        from: 0.0
        to: 1.0
        duration: Theme.durEnter
        easing.type: Theme.easing
        running: enterAnim.running
    }

    Component.onCompleted: bridge.uiReady()
}
