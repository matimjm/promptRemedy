import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Shapes
import QtQuick.Window
import AppTheme 1.0

ApplicationWindow {
    id: overlay

    // Tray-driven visibility. The window hides to the tray while idle and pops
    // to screen center during a wait (or when summoned for settings).
    property bool panelOpen: false       // summoned from the tray menu
    property bool userHidden: false      // dismissed to the tray by the user
    property bool doneLinger: false      // brief hold after a session finishes
    property bool pinned: true
    property bool toastVisible: false
    property string toastText: ""
    property color toastColor: Theme.ink
    property bool flashCommit: false
    property bool settingsPinned: false

    readonly property bool sessionActive: bridge.sessionPhase !== "IDLE"

    function hideToTray() {
        overlay.userHidden = true
        overlay.panelOpen = false
    }

    width: Theme.expandedW
    height: Theme.expandedH
    // Centered on the current screen -- the app is a focal card, not a corner
    // overlay. Sits slightly above dead-center for better ergonomics.
    x: Math.round((Screen.width - width) / 2)
    y: Math.round((Screen.height - height) / 2.3)
    visible: (sessionActive || panelOpen || doneLinger) && !userHidden
    color: "transparent"
    title: "Wait-Time Optimizer"
    flags: Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool

    Behavior on x {
        NumberAnimation { duration: Theme.animMs; easing.type: Easing.OutCubic }
    }
    Behavior on y {
        NumberAnimation { duration: Theme.animMs; easing.type: Easing.OutCubic }
    }

    QtObject {
        id: session
        property var currentQuestion: ({})
    }

    Connections {
        target: bridge
        // Tab switching is driven by the question payload, not the phase:
        // the ASKING phase signal always lands before onQuestionPayload, so
        // deciding there would use the previous question's kind (or none).
        function onQuestionPayload(q) {
            session.currentQuestion = q
            // A live question is the app's primary event: it must surface even
            // if the user dismissed the card to the tray (userHidden) or is
            // parked on the Settings tab (settingsPinned). Suppressing it would
            // strand the question on a hidden/background tab until the
            // orchestrator's answer timeout (300s) fails the session. Switching
            // the tab also clears settingsPinned via TabBar.onCurrentIndexChanged.
            if (q && q.kind) {
                overlay.userHidden = false
                if (q.kind === "mcq")
                    tabs.currentIndex = 1
                else if (q.kind === "slider")
                    tabs.currentIndex = 0
            }
        }
        function onRunStatusChanged(s) {
            runMonitor.runState = s
        }
        function onSessionPhaseChanged(p) {
            if (p === "CAPTURING")
                overlay.flashCommit = true
            // A fresh wait always pops the panel back up, cancelling any
            // lingering "done" hold or manual dismissal.
            if (p === "WAITING") {
                overlay.userHidden = false
                overlay.doneLinger = false
            }
            // Hold the finished panel briefly, then let it slip back to tray.
            if (p === "DONE") {
                overlay.doneLinger = true
                doneLingerTimer.restart()
            }
            if (p === "DONE" || p === "IDLE")
                session.currentQuestion = ({})
            if (overlay.settingsPinned)
                return
            if (p === "DONE"
                || p === "AGGREGATING"
                || p === "SNAPSHOT")
                tabs.currentIndex = 2
            else if (p === "WAITING"
                && !(session.currentQuestion && session.currentQuestion.kind))
                tabs.currentIndex = 2
        }
        function onProfileSnapshotCreated(version) {
            overlay.toastText = "profile v" + version + " saved"
            overlay.toastColor = Theme.ink
            overlay.toastVisible = true
            toastTimer.restart()
        }
        function onKeyInvalid(provider, reason) {
            overlay.toastText = provider + ": " + reason
            overlay.toastColor = Theme.danger
            overlay.toastVisible = true
            toastTimer.restart()
        }
        function onKeyStored(provider) {
            overlay.toastText = provider + ": key saved"
            overlay.toastColor = Theme.success
            overlay.toastVisible = true
            toastTimer.restart()
        }
        // Tray -> window control.
        function onPanelRequested(mode) {
            overlay.userHidden = false
            overlay.panelOpen = true
            if (mode === "settings")
                tabs.currentIndex = 3
        }
        function onPanelHidden() {
            overlay.panelOpen = false
        }
    }

    Timer {
        id: toastTimer
        interval: 2500
        onTriggered: overlay.toastVisible = false
    }

    Timer {
        id: flashTimer
        interval: 180
        running: overlay.flashCommit
        onTriggered: overlay.flashCommit = false
    }

    Timer {
        id: doneLingerTimer
        interval: 2500
        onTriggered: overlay.doneLinger = false
    }

    Shortcut {
        sequences: ["Escape"]
        onActivated: overlay.hideToTray()
    }

    // ----- Reusable components -----

    component SliderRow: RowLayout {
        id: sliderRow
        required property var def
        spacing: 8
        width: parent ? parent.width : 360

        Label {
            text: sliderRow.def.label || ""
            color: Theme.ink
            Layout.preferredWidth: 140
            wrapMode: Text.WordWrap
            font.pixelSize: 12
        }
        Slider {
            id: input
            from: Number(sliderRow.def.min)
            to: Number(sliderRow.def.max)
            stepSize: Number(sliderRow.def.step)
            value: sliderRow.def.default !== undefined
                ? Number(sliderRow.def.default)
                : Number(sliderRow.def.min)
            snapMode: Slider.SnapAlways
            Layout.fillWidth: true
            onPressedChanged: {
                if (!pressed)
                    bridge.sliderCommitted(sliderRow.def.sliderKey, value)
            }
        }
        Label {
            text: Number(input.value).toFixed(0) + " " + (sliderRow.def.unit || "")
            font.family: "Cascadia Mono"
            font.pixelSize: 12
            color: input.pressed || overlay.flashCommit ? Theme.accent : Theme.muted
            Layout.preferredWidth: 90
            horizontalAlignment: Text.AlignRight
            Behavior on color {
                ColorAnimation { duration: Theme.animMs; easing.type: Easing.OutCubic }
            }
        }
    }

    component McqPanel: Frame {
        id: mcqRoot
        property var question: ({})
        readonly property bool multi: !!(question && question.multi_select)
        property var selectedIds: []

        // A new question must never inherit the previous question's picks:
        // stale ids would let Confirm submit foreign option_ids.
        onQuestionChanged: selectedIds = []

        background: Rectangle {
            radius: Theme.cardRadius
            color: Theme.panel
            border.color: overlay.flashCommit ? Theme.accent : Theme.border
            Behavior on border.color {
                ColorAnimation { duration: Theme.animMs; easing.type: Easing.OutCubic }
            }
        }
        padding: 12

        Behavior on x {
            NumberAnimation { duration: Theme.animMs; easing.type: Easing.OutCubic }
        }

        ColumnLayout {
            anchors.fill: parent
            spacing: 10

            RowLayout {
                Layout.fillWidth: true
                Label {
                    text: (mcqRoot.question && mcqRoot.question.prompt) || "Question"
                    color: Theme.ink
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                    font.pixelSize: 13
                }
                Label {
                    text: (mcqRoot.question && mcqRoot.question.category) || ""
                    color: Theme.inkOnAccent
                    padding: 4
                    background: Rectangle { radius: 4; color: Theme.accent }
                    font.pixelSize: 10
                }
            }

            Flow {
                Layout.fillWidth: true
                spacing: 8
                Repeater {
                    model: (mcqRoot.question && mcqRoot.question.options) || []
                    delegate: Button {
                        required property var modelData
                        required property int index
                        checkable: true
                        checked: mcqRoot.selectedIds.indexOf(modelData.option_id) >= 0
                        text: (index + 1) + ". " + (modelData.label || "")
                        onClicked: {
                            const id = modelData.option_id
                            let next = mcqRoot.selectedIds.slice()
                            if (mcqRoot.multi) {
                                const i = next.indexOf(id)
                                if (i >= 0)
                                    next.splice(i, 1)
                                else
                                    next.push(id)
                            } else {
                                next = [id]
                            }
                            mcqRoot.selectedIds = next
                        }
                    }
                }
            }

            RowLayout {
                Layout.fillWidth: true
                Button {
                    flat: true
                    text: "Skip (S)"
                    onClicked: {
                        const qid = (mcqRoot.question && (mcqRoot.question.question_id || mcqRoot.question.item_id)) || ""
                        bridge.questionSkipped(qid)
                    }
                }
                Item { Layout.fillWidth: true }
                Button {
                    text: "Confirm"
                    highlighted: true
                    enabled: mcqRoot.selectedIds.length > 0
                    onClicked: {
                        const qid = (mcqRoot.question && (mcqRoot.question.question_id || mcqRoot.question.item_id)) || ""
                        bridge.mcqSelected(qid, mcqRoot.selectedIds)
                    }
                }
            }
        }

        Shortcut {
            sequences: ["S"]
            enabled: mcqRoot.visible
            onActivated: {
                const qid = (mcqRoot.question && (mcqRoot.question.question_id || mcqRoot.question.item_id)) || ""
                bridge.questionSkipped(qid)
            }
        }
        Shortcut {
            sequences: ["Return", "Enter"]
            enabled: mcqRoot.visible && mcqRoot.selectedIds.length > 0
            onActivated: {
                const qid = (mcqRoot.question && (mcqRoot.question.question_id || mcqRoot.question.item_id)) || ""
                bridge.mcqSelected(qid, mcqRoot.selectedIds)
            }
        }
    }

    component RunMonitor: Item {
        id: monitor
        property string runState: "idle"

        states: [
            State {
                name: "running"
                when: monitor.runState === "running"
            },
            State {
                name: "succeeded"
                when: monitor.runState === "succeeded"
            },
            State {
                name: "failed"
                when: monitor.runState === "failed" || monitor.runState === "cancelled"
            }
        ]

        transitions: [
            Transition {
                ColorAnimation { duration: Theme.animMs; easing.type: Easing.OutCubic }
                NumberAnimation { duration: Theme.animMs; easing.type: Easing.OutCubic }
            }
        ]

        ColumnLayout {
            anchors.centerIn: parent
            spacing: 12

            Item {
                Layout.alignment: Qt.AlignHCenter
                Layout.preferredWidth: 72
                Layout.preferredHeight: 72

                BusyIndicator {
                    anchors.centerIn: parent
                    running: monitor.runState === "running"
                    visible: running
                    width: 64
                    height: 64
                }

                Shape {
                    anchors.fill: parent
                    visible: monitor.runState === "succeeded"
                        || monitor.runState === "failed"
                        || monitor.runState === "cancelled"
                    opacity: visible ? 1 : 0
                    Behavior on opacity {
                        NumberAnimation { duration: Theme.animMs; easing.type: Easing.OutCubic }
                    }
                    ShapePath {
                        strokeWidth: 6
                        strokeColor: monitor.runState === "succeeded" ? Theme.success : Theme.danger
                        fillColor: "transparent"
                        capStyle: ShapePath.RoundCap
                        startX: 36; startY: 6
                        PathAngleArc {
                            centerX: 36; centerY: 36
                            radiusX: 30; radiusY: 30
                            startAngle: -90
                            sweepAngle: 300
                        }
                    }
                }
            }

            Label {
                Layout.alignment: Qt.AlignHCenter
                text: bridge.runStatusText
                color: Theme.ink
                font.pixelSize: 14
            }
            Label {
                id: elapsedLabel
                Layout.alignment: Qt.AlignHCenter
                text: "0s"
                color: Theme.muted
                font.family: "Cascadia Mono"
                font.pixelSize: 12
            }
            Timer {
                interval: 1000
                running: monitor.runState === "running"
                repeat: true
                property int secs: 0
                onTriggered: {
                    secs += 1
                    elapsedLabel.text = secs + "s"
                }
                onRunningChanged: {
                    if (running) {
                        secs = 0
                        elapsedLabel.text = "0s"
                    }
                }
            }
        }
    }

    // A provider key card (used for both the free and paid Settings groups).
    component KeyCard: Rectangle {
        id: keyRow
        required property var modelData
        Layout.fillWidth: true
        implicitHeight: keyCol.implicitHeight + 16
        radius: Theme.cardRadius
        color: Theme.panel
        border.color: keyRow.modelData.tier === "free" ? Theme.freeTag : Theme.border

        property string draftKey: ""

        ColumnLayout {
            id: keyCol
            anchors.fill: parent
            anchors.margins: 8
            spacing: 6

            RowLayout {
                Layout.fillWidth: true
                Label {
                    text: keyRow.modelData.label || keyRow.modelData.provider
                    color: Theme.ink
                    font.pixelSize: 13
                    Layout.fillWidth: true
                }
                Label {
                    text: keyRow.modelData.tier === "free" ? "FREE" : "PAID"
                    color: keyRow.modelData.tier === "free" ? Theme.inkOnAccent : Theme.muted
                    padding: 3
                    background: Rectangle {
                        radius: 4
                        color: keyRow.modelData.tier === "free" ? Theme.freeTag : "transparent"
                        border.color: keyRow.modelData.tier === "free" ? "transparent" : Theme.border
                    }
                    font.pixelSize: 9
                    font.bold: true
                }
                Label {
                    text: keyRow.modelData.configured ? "Configured" : "Not set"
                    color: keyRow.modelData.configured ? Theme.success : Theme.muted
                    font.pixelSize: 11
                }
            }

            Label {
                text: keyRow.modelData.hint || ""
                visible: text.length > 0
                color: Theme.muted
                font.pixelSize: 10
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }

            TextField {
                id: keyField
                Layout.fillWidth: true
                placeholderText: "Paste API key…"
                echoMode: TextInput.Password
                color: Theme.ink
                onTextChanged: keyRow.draftKey = text
            }

            RowLayout {
                Layout.fillWidth: true
                Button {
                    text: "Save"
                    highlighted: true
                    enabled: keyRow.draftKey.length > 0
                    onClicked: {
                        bridge.storeApiKey(keyRow.modelData.provider, keyRow.draftKey)
                        keyField.text = ""
                        keyRow.draftKey = ""
                    }
                }
                Button {
                    text: "Clear"
                    flat: true
                    enabled: keyRow.modelData.configured
                    onClicked: bridge.clearApiKey(keyRow.modelData.provider)
                }
                Item { Layout.fillWidth: true }
                Label {
                    visible: (keyRow.modelData.signup_url || "").length > 0
                    text: '<a href="' + (keyRow.modelData.signup_url || "") + '">Get token ↗</a>'
                    textFormat: Text.RichText
                    linkColor: Theme.accent
                    font.pixelSize: 11
                    onLinkActivated: function (link) { Qt.openUrlExternally(link) }
                }
            }
        }
    }

    // ----- Surface -----

    Rectangle {
        id: surface
        anchors.fill: parent
        radius: Theme.surfaceRadius
        // Opaque foreground card (the old 0.82-alpha fill read as a desktop
        // backdrop). A crisp lighter border lifts it off any wallpaper.
        color: Theme.surface
        border.color: Theme.surfaceBorder
        border.width: 1
        clip: true

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 12
            spacing: 8

            // Title bar
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 36
                color: Theme.panel
                radius: Theme.cardRadius

                RowLayout {
                    anchors.fill: parent
                    anchors.margins: 6
                    spacing: 6

                    Label {
                        text: "◉"
                        color: Theme.accent
                    }
                    Label {
                        text: "Wait-Time Optimizer"
                        color: Theme.ink
                        font.pixelSize: 13
                        Layout.fillWidth: true
                    }
                    ToolButton {
                        text: "End"
                        flat: true
                        visible: bridge.sessionPhase !== "IDLE"
                            && bridge.sessionPhase !== "DONE"
                        onClicked: bridge.endWaitSession()
                    }
                    ToolButton {
                        checkable: true
                        checked: overlay.pinned
                        text: "📌"
                        onToggled: {
                            overlay.pinned = checked
                            if (checked)
                                overlay.flags = Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                            else
                                overlay.flags = Qt.FramelessWindowHint | Qt.Tool
                        }
                    }
                    ToolButton {
                        text: "—"
                        flat: true
                        onClicked: overlay.hideToTray()
                    }
                    ToolButton {
                        text: "✕"
                        flat: true
                        // With a tray, ✕ hides to it. Without one there is no
                        // way to bring the window back, so ✕ must actually quit
                        // -- otherwise the process survives with no UI to close
                        // it. bridge.trayAvailable defaults true (hide-to-tray).
                        onClicked: {
                            if (bridge.trayAvailable)
                                overlay.hideToTray()
                            else
                                Qt.quit()
                        }
                    }
                }

                DragHandler {
                    target: null
                    onActiveChanged: if (active) overlay.startSystemMove()
                }
            }

            TabBar {
                id: tabs
                objectName: "tabs"
                Layout.fillWidth: true
                onCurrentIndexChanged: {
                    overlay.settingsPinned = (currentIndex === 3)
                    if (currentIndex === 3) {
                        bridge.refreshApiKeyStatuses()
                        bridge.refreshProviderProfiles()
                    }
                }

                TabButton { text: "Sliders" }
                TabButton { text: "Questions" }
                TabButton { text: "Run" }
                TabButton { text: "Settings" }
            }

            StackLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                currentIndex: tabs.currentIndex

                // Sliders panel
                ScrollView {
                    clip: true
                    ColumnLayout {
                        width: overlay.width - 48
                        spacing: 10
                        Repeater {
                            model: bridge.sliderCatalog
                            delegate: SliderRow {
                                required property var modelData
                                def: modelData
                                Layout.fillWidth: true
                            }
                        }
                    }
                }

                // MCQ panel
                Item {
                    McqPanel {
                        anchors.fill: parent
                        anchors.margins: 4
                        question: session.currentQuestion && session.currentQuestion.kind === "mcq"
                            ? session.currentQuestion
                            : {
                                prompt: "Waiting for a question…",
                                category: "",
                                options: [],
                                multi_select: false
                            }
                    }
                }

                // Run monitor
                Item {
                    RunMonitor {
                        id: runMonitor
                        anchors.fill: parent
                    }
                }

                // Settings: free-first provider tokens + routing profile
                ScrollView {
                    clip: true
                    ColumnLayout {
                        width: overlay.width - 48
                        spacing: 12

                        Label {
                            text: "Provider routing"
                            color: Theme.ink
                            font.pixelSize: 14
                            font.bold: true
                        }
                        Label {
                            Layout.fillWidth: true
                            text: "Free public endpoints are the default — no paid key "
                                + "required. “test-free” is the guaranteed "
                                + "zero-cost route."
                            color: Theme.muted
                            font.pixelSize: 11
                            wrapMode: Text.WordWrap
                        }
                        ComboBox {
                            id: profileCombo
                            Layout.fillWidth: true
                            model: bridge.providerProfiles
                            textRole: "name"
                            // Keep selection in sync with bridge without re-entrant loops
                            property bool syncing: false
                            Component.onCompleted: syncFromBridge()
                            Connections {
                                target: bridge
                                function onActiveProviderProfileChanged() {
                                    profileCombo.syncFromBridge()
                                }
                                function onProviderProfilesChanged() {
                                    profileCombo.syncFromBridge()
                                }
                            }
                            function syncFromBridge() {
                                syncing = true
                                const active = bridge.activeProviderProfile
                                let idx = -1
                                for (let i = 0; i < model.length; i++) {
                                    const row = model[i]
                                    const name = row && row.name !== undefined ? row.name : row
                                    if (name === active) {
                                        idx = i
                                        break
                                    }
                                }
                                if (idx >= 0)
                                    currentIndex = idx
                                syncing = false
                            }
                            onActivated: function (index) {
                                if (syncing)
                                    return
                                const row = model[index]
                                const name = row && row.name !== undefined ? row.name : String(row)
                                if (name && name !== bridge.activeProviderProfile)
                                    bridge.setProviderProfile(name)
                            }
                        }

                        // ---- Free tier (recommended) ----
                        Label {
                            text: "Free API tokens — recommended"
                            color: Theme.ink
                            font.pixelSize: 14
                            font.bold: true
                        }
                        Label {
                            Layout.fillWidth: true
                            text: "Each free provider needs a no-cost signup token (no "
                                + "credit card). Paste one and it becomes your primary, "
                                + "zero-cost path. Keys stay in Windows Credential Manager."
                            color: Theme.muted
                            font.pixelSize: 11
                            wrapMode: Text.WordWrap
                        }
                        Repeater {
                            model: bridge.apiKeyStatuses.filter(function (r) {
                                return r.tier === "free"
                            })
                            delegate: KeyCard {}
                        }

                        // ---- Paid tier (optional) ----
                        Label {
                            text: "Paid providers — optional"
                            color: Theme.ink
                            font.pixelSize: 14
                            font.bold: true
                        }
                        Label {
                            Layout.fillWidth: true
                            text: "Only needed for frontier models. Billed by the "
                                + "provider — leave blank to stay entirely free."
                            color: Theme.muted
                            font.pixelSize: 11
                            wrapMode: Text.WordWrap
                        }
                        Repeater {
                            model: bridge.apiKeyStatuses.filter(function (r) {
                                return r.tier !== "free"
                            })
                            delegate: KeyCard {}
                        }
                    }
                }
            }

            // Status bar
            RowLayout {
                Layout.fillWidth: true
                Label {
                    text: bridge.sessionPhase
                    color: Theme.muted
                    font.family: "Cascadia Mono"
                    font.pixelSize: 11
                }
                Item { Layout.fillWidth: true }
                Label {
                    text: "local"
                    color: Theme.muted
                    font.pixelSize: 11
                }
            }
        }

        // Toast
        Rectangle {
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.bottom: parent.bottom
            anchors.bottomMargin: 48
            width: toastLabel.implicitWidth + 24
            height: 32
            radius: Theme.cardRadius
            color: Theme.panel
            border.color: Theme.border
            visible: overlay.toastVisible
            opacity: visible ? 1 : 0
            Behavior on opacity {
                NumberAnimation { duration: Theme.animMs; easing.type: Easing.OutCubic }
            }
            Label {
                id: toastLabel
                anchors.centerIn: parent
                text: overlay.toastText
                color: overlay.toastColor
                font.pixelSize: 12
            }
        }

        // Declarative states keyed by bridge.sessionPhase
        states: [
            State {
                name: "idle"
                when: bridge.sessionPhase === "IDLE"
            },
            State {
                name: "waiting"
                when: bridge.sessionPhase === "WAITING"
            },
            State {
                name: "asking"
                when: bridge.sessionPhase === "ASKING"
            },
            State {
                name: "capturing"
                when: bridge.sessionPhase === "CAPTURING"
                PropertyChanges { surface.border.color: Theme.accent }
            },
            State {
                name: "done"
                when: bridge.sessionPhase === "DONE"
            }
        ]

        transitions: [
            Transition {
                from: "*"; to: "*"
                ColorAnimation {
                    duration: 150
                    easing.type: Easing.OutCubic
                }
                NumberAnimation {
                    duration: 150
                    easing.type: Easing.OutCubic
                }
            }
        ]
    }

    Component.onCompleted: bridge.uiReady()
}
