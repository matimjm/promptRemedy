import QtQuick
import QtQuick.Layouts
import AppTheme 1.0

/*
 * One MCQ answer.
 *
 * A full-width row rather than a pill in a Flow: option labels run to 60
 * characters and 2-5 of them arrive per question, so a wrapping pill cluster
 * reflows unpredictably and reads as noise. A stacked row is scannable at a
 * glance and gives every option the same 44 px hit target.
 *
 * The leading keycap is not decoration -- the digit really does select the row.
 */
Rectangle {
    id: root

    property string label: ""
    property int ordinal: 1
    property bool selected: false

    signal toggled()

    Layout.fillWidth: true
    implicitHeight: Math.max(Theme.rowHeight, text.implicitHeight + Theme.s4)
    radius: Theme.radiusControl
    color: root.selected
        ? Theme.raised
        : (hover.hovered ? Qt.rgba(1, 1, 1, 0.03) : "transparent")

    Behavior on color {
        ColorAnimation { duration: Theme.durFast; easing.type: Theme.easing }
    }

    // Accent rail marks the selection without spending the accent on a fill.
    // It sits *outside* the text column so the keycap stays optically aligned
    // with the question's left edge whether or not the row is selected.
    Rectangle {
        width: 2
        radius: 1
        height: 22
        anchors.left: parent.left
        anchors.leftMargin: -Theme.s2
        anchors.verticalCenter: parent.verticalCenter
        color: Theme.accent
        opacity: root.selected ? 1 : 0

        Behavior on opacity {
            NumberAnimation { duration: Theme.durFast; easing.type: Theme.easing }
        }
    }

    RowLayout {
        anchors.fill: parent
        // Zero, not s3: the keycap must line up with the question text above,
        // otherwise the option block reads as indented from the prompt.
        anchors.leftMargin: 0
        anchors.rightMargin: Theme.s3
        spacing: Theme.s3

        Rectangle {
            Layout.preferredWidth: 20
            Layout.preferredHeight: 20
            Layout.alignment: Qt.AlignTop
            Layout.topMargin: Theme.s3
            radius: Theme.radiusChip
            color: root.selected ? Theme.accent : "transparent"
            border.width: 1
            border.color: root.selected ? Theme.accent : Theme.line

            Behavior on color {
                ColorAnimation { duration: Theme.durFast; easing.type: Theme.easing }
            }

            Text {
                anchors.centerIn: parent
                text: String(root.ordinal)
                color: root.selected ? Theme.inkOnAccent : Theme.ink3
                font.family: Theme.fontMono
                font.pixelSize: Theme.sizeMicro
                renderType: Text.NativeRendering
            }
        }

        Text {
            id: text
            Layout.fillWidth: true
            Layout.alignment: Qt.AlignVCenter
            text: root.label
            color: root.selected ? Theme.ink : Theme.ink2
            font.family: Theme.fontText
            font.pixelSize: Theme.sizeBody
            wrapMode: Text.WordWrap
            renderType: Text.NativeRendering

            Behavior on color {
                ColorAnimation { duration: Theme.durFast; easing.type: Theme.easing }
            }
        }
    }

    HoverHandler { id: hover }
    TapHandler { onTapped: root.toggled() }
}
