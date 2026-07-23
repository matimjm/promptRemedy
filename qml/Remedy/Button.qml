import QtQuick
import QtQuick.Templates as T
import AppTheme 1.0

/*
 * Three buttons in one, selected by the standard Controls properties so callers
 * stay idiomatic:
 *
 *   highlighted: true  -> the primary action (accent fill, dark ink)
 *   flat: true         -> a quiet action (no fill, no border)
 *   otherwise          -> a secondary action (hairline border)
 *
 * There is deliberately no hover glow, gradient or drop shadow: depth in this
 * shell belongs to the card alone.
 */
T.Button {
    id: control

    implicitWidth: Math.max(
        contentItem.implicitWidth + leftPadding + rightPadding,
        control.flat ? 0 : 84)
    implicitHeight: Theme.controlHeight
    leftPadding: control.flat ? Theme.s2 : Theme.s4
    rightPadding: control.flat ? Theme.s2 : Theme.s4

    font.family: Theme.fontText
    font.pixelSize: Theme.sizeCaption
    font.bold: control.highlighted

    contentItem: Text {
        text: control.text
        font: control.font
        color: {
            if (!control.enabled)
                return Theme.ink3
            if (control.highlighted)
                return Theme.inkOnAccent
            return control.hovered ? Theme.ink : Theme.ink2
        }
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
        renderType: Text.NativeRendering

        Behavior on color {
            ColorAnimation { duration: Theme.durFast; easing.type: Theme.easing }
        }
    }

    background: Rectangle {
        radius: Theme.radiusControl
        color: {
            if (control.highlighted)
                return control.enabled
                    ? (control.down ? Qt.darker(Theme.accent, 1.15) : Theme.accent)
                    : Theme.raised
            if (control.down)
                return Theme.raised
            return control.hovered ? Theme.raised : "transparent"
        }
        border.width: control.flat || control.highlighted ? 0 : 1
        border.color: Theme.line

        Behavior on color {
            ColorAnimation { duration: Theme.durFast; easing.type: Theme.easing }
        }
    }
}
