import QtQuick
import QtQuick.Layouts
import QtQuick.Shapes
import AppTheme 1.0

/*
 * Narration for every non-question moment: PREPARING, WAITING/ASKING-with-no-
 * question-yet, AGGREGATING/SNAPSHOT and DONE.
 *
 * `prepText` rides its own bridge property on purpose. `SessionController.
 * _run_graph` rewrites phase and run status from *every* streamed chunk, so
 * prose placed in either would be wiped; prepStatus is the one channel the
 * IDLE reset does not touch, which is why the "no questions because X" reason
 * arrives there.
 */
Item {
    id: root

    property string mode: "run"          // "prep" | "run" | "done"
    property string runState: "idle"
    property string statusText: ""
    property string prepText: ""
    property int questionsReady: 0

    readonly property bool busy: root.mode !== "done"
        && root.runState === "running"
    readonly property bool failed: root.runState === "failed"
        || root.runState === "cancelled"

    implicitHeight: Math.max(column.implicitHeight + Theme.s6 * 2, 220)

    ColumnLayout {
        id: column
        anchors.centerIn: parent
        width: parent.width - Theme.s6 * 2
        spacing: Theme.s4

        // -- Indicator -------------------------------------------------------
        Item {
            Layout.alignment: Qt.AlignHCenter
            Layout.preferredWidth: 56
            Layout.preferredHeight: 56

            // Track
            Shape {
                anchors.fill: parent
                ShapePath {
                    strokeWidth: 3
                    strokeColor: Theme.line
                    fillColor: "transparent"
                    capStyle: ShapePath.RoundCap
                    startX: 28; startY: 4
                    PathAngleArc {
                        centerX: 28; centerY: 28
                        radiusX: 24; radiusY: 24
                        startAngle: -90
                        sweepAngle: 360
                    }
                }
            }

            // Sweep. `running` follows the phase, so a settled card schedules
            // no animation and the idle process stays at zero wakeups.
            Shape {
                id: sweep
                anchors.fill: parent
                visible: root.busy
                ShapePath {
                    strokeWidth: 3
                    strokeColor: Theme.accent
                    fillColor: "transparent"
                    capStyle: ShapePath.RoundCap
                    startX: 28; startY: 4
                    PathAngleArc {
                        centerX: 28; centerY: 28
                        radiusX: 24; radiusY: 24
                        startAngle: -90
                        sweepAngle: 90
                    }
                }
                RotationAnimation on rotation {
                    // `root.visible` matters as much as `busy`: StackLayout
                    // only hides the pages it is not showing, and an infinite
                    // animation on a hidden page keeps the render loop awake
                    // at 60 fps for something nobody can see. Measured at
                    // ~28% CPU while a static question was on screen.
                    running: root.busy && root.visible
                    from: 0; to: 360
                    duration: 1100
                    loops: Animation.Infinite
                }
            }

            // Terminal ring: the one place green and red appear.
            Shape {
                anchors.fill: parent
                visible: root.mode === "done" || root.failed
                ShapePath {
                    strokeWidth: 3
                    strokeColor: root.failed ? Theme.bad : Theme.ok
                    fillColor: "transparent"
                    capStyle: ShapePath.RoundCap
                    startX: 28; startY: 4
                    PathAngleArc {
                        centerX: 28; centerY: 28
                        radiusX: 24; radiusY: 24
                        startAngle: -90
                        sweepAngle: 360
                    }
                }
            }

            Text {
                anchors.centerIn: parent
                visible: root.questionsReady > 0 && root.mode === "prep"
                text: String(root.questionsReady)
                color: Theme.ink
                font.family: Theme.fontMono
                font.pixelSize: Theme.sizeTitle
                renderType: Text.NativeRendering
            }
        }

        // -- Headline --------------------------------------------------------
        Text {
            Layout.fillWidth: true
            horizontalAlignment: Text.AlignHCenter
            text: {
                if (root.mode === "prep")
                    return "Reading your workspace"
                if (root.mode === "done")
                    return root.failed ? "Session ended" : "All done"
                return "Waiting on the model"
            }
            color: Theme.ink
            font.family: Theme.fontDisplay
            font.pixelSize: Theme.sizeTitle
            wrapMode: Text.WordWrap
            renderType: Text.NativeRendering
        }

        // -- Prep prose (its own channel; see the note above) -----------------
        Text {
            Layout.fillWidth: true
            horizontalAlignment: Text.AlignHCenter
            text: root.prepText
            visible: text.length > 0
            color: Theme.ink2
            font.family: Theme.fontText
            font.pixelSize: Theme.sizeCaption
            lineHeight: 1.35
            wrapMode: Text.WordWrap
            renderType: Text.NativeRendering
        }

        // -- Machine state, quietly -------------------------------------------
        Text {
            Layout.alignment: Qt.AlignHCenter
            text: root.statusText
            visible: text.length > 0
            color: Theme.ink3
            font.family: Theme.fontMono
            font.pixelSize: Theme.sizeMicro
            renderType: Text.NativeRendering
        }
    }
}
