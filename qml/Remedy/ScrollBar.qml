import QtQuick
import QtQuick.Templates as T
import AppTheme 1.0

/*
 * A hairline that appears on interaction and gets out of the way otherwise.
 * `opacity` is driven by a Behavior rather than a running animation, so an
 * untouched scroll view costs nothing while the app idles in the tray.
 */
T.ScrollBar {
    id: control

    implicitWidth: 10
    implicitHeight: 10
    padding: 2
    visible: control.policy !== T.ScrollBar.AlwaysOff

    contentItem: Rectangle {
        implicitWidth: 6
        implicitHeight: 6
        radius: width / 2
        color: control.pressed ? Theme.ink2 : Theme.ink3
        opacity: control.policy === T.ScrollBar.AlwaysOn
            || control.active ? 0.9 : 0.0

        Behavior on opacity {
            NumberAnimation { duration: Theme.durBase; easing.type: Theme.easing }
        }
        Behavior on color {
            ColorAnimation { duration: Theme.durFast; easing.type: Theme.easing }
        }
    }
}
