import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import AppTheme 1.0

/*
 * One-time workspace-analysis disclosure.
 *
 * Shown until `bridge.workspaceEgressDecided`. Deliberately not modal and
 * deliberately below the header: it must never compete with a live question
 * for the click, and the engineer deserves to know why this session's
 * questions are the plain locally-derived ones.
 *
 * The copy enumerates exactly what leaves the machine. Do not soften it.
 */
Item {
    id: root

    signal decided(bool share)

    implicitHeight: visible ? column.implicitHeight + Theme.s4 * 2 : 0

    Rectangle {
        anchors.fill: parent
        color: Theme.raised
    }
    Rectangle {
        anchors.left: parent.left
        anchors.top: parent.top
        anchors.bottom: parent.bottom
        width: 2
        color: Theme.accent
    }
    Rectangle {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        height: 1
        color: Theme.line
    }

    ColumnLayout {
        id: column
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        anchors.leftMargin: Theme.s5
        anchors.rightMargin: Theme.s5
        spacing: Theme.s2

        Text {
            text: "Sharper questions about this repo?"
            color: Theme.ink
            font.family: Theme.fontText
            font.pixelSize: Theme.sizeBody
            font.bold: true
            renderType: Text.NativeRendering
        }

        Text {
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            color: Theme.ink2
            font.family: Theme.fontText
            font.pixelSize: Theme.sizeMicro
            lineHeight: 1.35
            renderType: Text.NativeRendering
            text: "To write them, a free public endpoint is sent a short "
                + "extract of this workspace: the folder name; file and folder "
                + "names, including ones named auth, payment or secret; how "
                + "many files each folder holds; which config files exist "
                + "(names only); README/CLAUDE.md headings; and the answers "
                + "you have already given about this repo. No file contents, "
                + "no code, no absolute paths. Until you choose, questions are "
                + "written locally only. Change it any time in Settings."
        }

        RowLayout {
            spacing: Theme.s2
            Button {
                objectName: "consentShareButton"
                text: "Share extracts"
                highlighted: true
                onClicked: root.decided(true)
            }
            Button {
                objectName: "consentDeclineButton"
                text: "Keep it local"
                onClicked: root.decided(false)
            }
            Item { Layout.fillWidth: true }
        }
    }
}
