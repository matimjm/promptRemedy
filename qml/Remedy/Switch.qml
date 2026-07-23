import QtQuick
import QtQuick.Templates as T
import AppTheme 1.0

/*
 * Used for the workspace-analysis consent decision, so the visual state must be
 * unambiguous at a glance: accent track means "extracts leave this machine".
 * The caller re-asserts `checked` as a binding after toggling so the control
 * shows backend-confirmed state, never an optimistic guess.
 */
T.Switch {
    id: control

    implicitWidth: indicator.implicitWidth
        + (control.text.length > 0 ? contentItem.implicitWidth + spacing : 0)
    implicitHeight: Math.max(indicator.implicitHeight, contentItem.implicitHeight)
    spacing: Theme.s3

    font.family: Theme.fontText
    font.pixelSize: Theme.sizeCaption

    indicator: Rectangle {
        implicitWidth: 38
        implicitHeight: 22
        x: 0
        y: (control.height - height) / 2
        radius: height / 2
        color: control.checked ? Theme.accent : Theme.raised
        border.width: 1
        border.color: control.checked ? Theme.accent : Theme.line

        Behavior on color {
            ColorAnimation { duration: Theme.durBase; easing.type: Theme.easing }
        }

        Rectangle {
            x: control.checked ? parent.width - width - 3 : 3
            y: (parent.height - height) / 2
            width: 14
            height: 14
            radius: 7
            color: control.checked ? Theme.inkOnAccent : Theme.ink3

            Behavior on x {
                NumberAnimation { duration: Theme.durBase; easing.type: Theme.easing }
            }
            Behavior on color {
                ColorAnimation { duration: Theme.durBase; easing.type: Theme.easing }
            }
        }
    }

    contentItem: Text {
        leftPadding: control.indicator.width + control.spacing
        text: control.text
        font: control.font
        color: Theme.ink2
        wrapMode: Text.WordWrap
        verticalAlignment: Text.AlignVCenter
        renderType: Text.NativeRendering
    }
}
