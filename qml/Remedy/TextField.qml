import QtQuick
import QtQuick.Templates as T
import AppTheme 1.0

/*
 * A recessed well rather than a boxed control: the field reads as a hole in the
 * card, and the accent hairline on focus is the only state change.
 */
T.TextField {
    id: control

    implicitWidth: 160
    implicitHeight: Theme.controlHeight
    leftPadding: Theme.s3
    rightPadding: Theme.s3
    topPadding: 0
    bottomPadding: 0

    color: Theme.ink
    selectionColor: Theme.accent
    selectedTextColor: Theme.inkOnAccent
    placeholderTextColor: Theme.ink3
    verticalAlignment: TextInput.AlignVCenter

    font.family: Theme.fontText
    font.pixelSize: Theme.sizeCaption
    renderType: Text.NativeRendering

    // `echoMode: Password` on an API-key field must not leak the key through
    // the predictive-text / IME pipeline.
    inputMethodHints: control.echoMode === TextInput.Password
        ? Qt.ImhSensitiveData | Qt.ImhNoPredictiveText
        : Qt.ImhNone

    // T.TextField draws no placeholder of its own -- unlike the stock styles,
    // a custom style must supply one or `placeholderText` silently does nothing.
    Text {
        x: control.leftPadding
        y: control.topPadding
        width: control.width - control.leftPadding - control.rightPadding
        height: control.height - control.topPadding - control.bottomPadding
        text: control.placeholderText
        font: control.font
        color: control.placeholderTextColor
        verticalAlignment: control.verticalAlignment
        visible: control.length === 0 && control.preeditText.length === 0
        elide: Text.ElideRight
        renderType: Text.NativeRendering
    }

    background: Rectangle {
        radius: Theme.radiusControl
        color: Theme.raised
        border.width: 1
        border.color: control.activeFocus ? Theme.accent : Theme.line

        Behavior on border.color {
            ColorAnimation { duration: Theme.durFast; easing.type: Theme.easing }
        }
    }
}
