import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import AppTheme 1.0

/*
 * Settings is a mode of the same card, not a peer tab of the live question --
 * a question arriving clears `settingsMode`, so this can never hold the screen
 * while the orchestrator waits out its answer timeout.
 *
 * Order is deliberate: privacy first, then the zero-cost path, then paid keys,
 * then the spend ceiling that makes paid keys reachable at all.
 */
Item {
    id: root

    property int maxHeight: 560

    implicitHeight: Math.min(flick.contentHeight + Theme.s5, root.maxHeight)

    component Heading: Text {
        color: Theme.ink
        font.family: Theme.fontDisplay
        font.pixelSize: Theme.sizeTitle
        renderType: Text.NativeRendering
    }

    component Note: Text {
        color: Theme.ink3
        font.family: Theme.fontText
        font.pixelSize: Theme.sizeMicro
        wrapMode: Text.WordWrap
        lineHeight: 1.35
        renderType: Text.NativeRendering
    }

    component Rule: Rectangle {
        implicitHeight: 1
        color: Theme.line
    }

    Flickable {
        id: flick
        anchors.fill: parent
        anchors.leftMargin: Theme.s5
        anchors.rightMargin: Theme.s3
        anchors.topMargin: Theme.s4
        anchors.bottomMargin: Theme.s4
        contentWidth: width
        contentHeight: column.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        ScrollBar.vertical: ScrollBar {}

        ColumnLayout {
            id: column
            width: flick.width - Theme.s3
            spacing: Theme.s3

            // -- Privacy -------------------------------------------------------
            Heading { text: "Workspace analysis" }

            Switch {
                objectName: "egressSwitch"
                Layout.fillWidth: true
                text: "Share this repo's names with the free model"
                checked: bridge.workspaceEgressEnabled
                onToggled: {
                    const want = checked
                    // Clicking a Switch assigns `checked` imperatively and
                    // destroys the binding. Re-assert it so the control renders
                    // backend-confirmed state: a privacy switch must never show
                    // an optimistic lie.
                    checked = Qt.binding(function () {
                        return bridge.workspaceEgressEnabled
                    })
                    bridge.setWorkspaceEgress(want)
                }
            }

            Note {
                Layout.fillWidth: true
                text: "On: file and folder names, per-folder counts, the names "
                    + "of config files, README/CLAUDE.md headings and your "
                    + "previous answers are sent to the free endpoint so it can "
                    + "write repo-specific questions. Never file contents. "
                    + "Off: every question is written locally and nothing about "
                    + "this workspace leaves the machine."
            }

            Rule { Layout.fillWidth: true; Layout.topMargin: Theme.s2 }

            // -- Routing -------------------------------------------------------
            Heading { text: "Provider routing" }
            Note {
                Layout.fillWidth: true
                text: "Free public endpoints are the default — no paid key "
                    + "required. “test-free” is the guaranteed zero-cost route."
            }

            ComboBox {
                id: profileCombo
                objectName: "profileCombo"
                Layout.fillWidth: true
                model: bridge.providerProfiles
                textRole: "name"

                // Keep the selection in step with the backend without a
                // re-entrant loop between binding and activation.
                property bool syncing: false

                function syncFromBridge() {
                    syncing = true
                    const active = bridge.activeProviderProfile
                    for (let i = 0; i < model.length; i++) {
                        const row = model[i]
                        const name = row && row.name !== undefined ? row.name : row
                        if (name === active) {
                            currentIndex = i
                            break
                        }
                    }
                    syncing = false
                }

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

                onActivated: function (index) {
                    if (syncing)
                        return
                    const row = model[index]
                    const name = row && row.name !== undefined
                        ? row.name : String(row)
                    if (name && name !== bridge.activeProviderProfile)
                        bridge.setProviderProfile(name)
                }
            }

            Rule { Layout.fillWidth: true; Layout.topMargin: Theme.s2 }

            // -- Free tier (the recommended path) -------------------------------
            Heading { text: "Free API tokens" }
            Note {
                Layout.fillWidth: true
                text: "Each free provider needs a no-cost signup token — no "
                    + "credit card. Paste one and it becomes your primary, "
                    + "zero-cost path. Keys are stored in Windows Credential "
                    + "Manager, never in this app's database or logs."
            }
            Repeater {
                model: bridge.apiKeyStatuses.filter(function (r) {
                    return r.tier === "free"
                })
                delegate: ProviderKeyCard { Layout.fillWidth: true }
            }

            Rule { Layout.fillWidth: true; Layout.topMargin: Theme.s2 }

            // -- Paid tier ------------------------------------------------------
            Heading { text: "Paid providers" }
            Note {
                Layout.fillWidth: true
                text: "Only needed for frontier models. Billed by the provider "
                    + "— leave blank to stay entirely free."
            }
            Repeater {
                model: bridge.apiKeyStatuses.filter(function (r) {
                    return r.tier !== "free"
                })
                delegate: ProviderKeyCard { Layout.fillWidth: true }
            }

            Rule { Layout.fillWidth: true; Layout.topMargin: Theme.s2 }

            // -- Spend ceiling ---------------------------------------------------
            Heading { text: "Spending limits" }
            BudgetCard { Layout.fillWidth: true }

            Item { Layout.preferredHeight: Theme.s4 }
        }
    }
}
