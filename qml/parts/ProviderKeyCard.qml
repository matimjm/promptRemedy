import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import AppTheme 1.0

/*
 * One provider token row.
 *
 * Row shape from backend/providers.py::api_key_statuses():
 *   provider | label | tier ("free"|"byok") | hint | signup_url | configured
 *
 * The key never round-trips through this component's state beyond the draft in
 * the field: `storeApiKey` validates and hands it to the OS keyring on a worker
 * thread, and the field is cleared immediately after.
 */
Item {
    id: root

    required property var modelData
    property string draftKey: ""

    readonly property bool isFree: root.modelData.tier === "free"

    implicitHeight: column.implicitHeight + Theme.s4

    Rectangle {
        anchors.fill: parent
        anchors.topMargin: Theme.s1
        anchors.bottomMargin: Theme.s1
        radius: Theme.radiusControl
        color: "transparent"
        border.width: 1
        border.color: Theme.line
    }

    ColumnLayout {
        id: column
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.margins: Theme.s3
        anchors.topMargin: Theme.s3
        spacing: Theme.s2

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.s2

            Text {
                text: root.modelData.label || root.modelData.provider
                color: Theme.ink
                font.family: Theme.fontText
                font.pixelSize: Theme.sizeBody
                renderType: Text.NativeRendering
            }

            // The free tier is the recommended zero-cost path, so it is the
            // one that gets a filled badge.
            Rectangle {
                Layout.preferredWidth: tierLabel.implicitWidth + Theme.s2
                Layout.preferredHeight: 16
                radius: 4
                color: root.isFree ? Theme.freeTag : "transparent"
                border.width: root.isFree ? 0 : 1
                border.color: Theme.line
                Text {
                    id: tierLabel
                    anchors.centerIn: parent
                    text: root.isFree ? "FREE" : "PAID"
                    color: root.isFree ? Theme.inkOnAccent : Theme.ink3
                    font.family: Theme.fontText
                    font.pixelSize: 9
                    font.bold: true
                    renderType: Text.NativeRendering
                }
            }

            Item { Layout.fillWidth: true }

            Text {
                text: root.modelData.configured ? "Configured" : "Not set"
                color: root.modelData.configured ? Theme.ok : Theme.ink3
                font.family: Theme.fontText
                font.pixelSize: Theme.sizeMicro
                renderType: Text.NativeRendering
            }
        }

        Text {
            Layout.fillWidth: true
            text: root.modelData.hint || ""
            visible: text.length > 0
            color: Theme.ink3
            font.family: Theme.fontText
            font.pixelSize: Theme.sizeMicro
            wrapMode: Text.WordWrap
            lineHeight: 1.3
            renderType: Text.NativeRendering
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.s2

            TextField {
                id: keyField
                Layout.fillWidth: true
                placeholderText: "Paste API key…"
                echoMode: TextInput.Password
                onTextChanged: root.draftKey = text
            }
            Button {
                text: "Save"
                highlighted: true
                enabled: root.draftKey.length > 0
                onClicked: {
                    bridge.storeApiKey(root.modelData.provider, root.draftKey)
                    keyField.text = ""
                    root.draftKey = ""
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.s2

            Button {
                text: "Clear"
                flat: true
                enabled: root.modelData.configured
                onClicked: bridge.clearApiKey(root.modelData.provider)
            }
            Item { Layout.fillWidth: true }
            Text {
                visible: String(root.modelData.signup_url || "").length > 0
                text: "Get a free token"
                color: Theme.accent
                font.family: Theme.fontText
                font.pixelSize: Theme.sizeMicro
                renderType: Text.NativeRendering
                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: Qt.openUrlExternally(root.modelData.signup_url)
                }
            }
        }
    }
}
