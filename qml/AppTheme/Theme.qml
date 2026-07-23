pragma Singleton
import QtQuick

/*
 * Design tokens for the Wait-Time Optimizer shell.
 *
 * The visual language is "an instrument at rest": a calm graphite card, depth
 * from a real shadow rather than from borders, hairlines instead of nested
 * boxes, and exactly one accent reserved for interactive state. Green and red
 * appear only in the run monitor's terminal states, so a flash of colour in
 * peripheral vision always means "your prompt finished".
 *
 * Two elevations exist and no more: the card (`base`) and a selected/recessed
 * row (`raised`). Anything that wants to look like a third layer is a mistake --
 * use space or a hairline instead.
 *
 * These values are mirrored in ui_ux_storyboard.typ; change both together.
 */
QtObject {
    id: theme

    // -- Surfaces ------------------------------------------------------------
    readonly property color base: "#131316"      // the card fill
    readonly property color raised: "#1C1C21"    // selected row, input well
    readonly property color line: "#2A2A31"      // hairline separator / border
    readonly property color scrim: "#0D0D0F"     // behind the card, if ever needed

    // -- Ink -----------------------------------------------------------------
    readonly property color ink: "#EDEDF0"       // primary text
    readonly property color ink2: "#9C9CA6"      // secondary text
    readonly property color ink3: "#6B6B75"      // tertiary: labels, hints, chrome

    // -- Signal --------------------------------------------------------------
    // One accent, interactive state only: the selected option, the primary
    // action, the eyebrow category. Never decorative.
    readonly property color accent: "#5AC8E8"
    readonly property color inkOnAccent: "#06232E"  // ink on accent fills
    // NOTE: this must not be named `onAccent` -- QML parses any `on*`
    // identifier as a signal handler, and the component fails to load.
    readonly property color ok: "#63C68A"        // terminal: succeeded
    readonly property color bad: "#E0708A"       // terminal: failed / cancelled
    // The free tier is the recommended zero-cost path (CLAUDE.md), so it is
    // badged with the positive colour rather than the accent.
    readonly property color freeTag: "#63C68A"

    // -- Type ----------------------------------------------------------------
    // Windows-native metrics without the stock Fluent control look. Display is
    // optical-sized for headlines, Text for UI copy; mono is reserved for
    // values, counters and identifiers.
    readonly property string fontDisplay: "Segoe UI Variable Display"
    readonly property string fontText: "Segoe UI Variable Text"
    readonly property string fontMono: "Cascadia Mono"
    readonly property string fontIcon: "Segoe Fluent Icons"

    // Three sizes carry the whole UI. `font.pixelSize` is an int in QML --
    // fractional values fail to load the component, so keep these integral.
    readonly property int sizeDisplay: 19        // the question
    readonly property int sizeTitle: 15          // section headings
    readonly property int sizeBody: 13           // option labels, body copy
    readonly property int sizeCaption: 12        // hints, secondary lines
    readonly property int sizeMicro: 10          // eyebrows, badges, keycaps

    // -- Space ---------------------------------------------------------------
    // 4px grid. Use these rather than ad-hoc numbers so rhythm stays consistent.
    readonly property int s1: 4
    readonly property int s2: 8
    readonly property int s3: 12
    readonly property int s4: 16
    readonly property int s5: 20
    readonly property int s6: 28

    // -- Shape ---------------------------------------------------------------
    readonly property int radiusCard: 14
    readonly property int radiusControl: 8
    readonly property int radiusChip: 5
    readonly property int rowHeight: 44          // option row hit target
    readonly property int controlHeight: 32

    // -- Motion --------------------------------------------------------------
    // Short and eased. `durEnter` is the card's arrival, which is the single
    // most legible signal that the app is a deliberate product rather than a
    // window that blinked into existence.
    readonly property int durFast: 120
    readonly property int durBase: 150
    readonly property int durEnter: 180
    readonly property int easing: Easing.OutCubic

    // -- Window --------------------------------------------------------------
    // The companion sizes to its content; Settings is a deliberately larger
    // mode of the same window.
    readonly property int cardWidth: 460
    readonly property int cardWidthSettings: 520
    readonly property int cardHeightSettings: 680
    // Room around the card inside the transparent window, so the drop shadow
    // has somewhere to fall.
    readonly property int shadowMargin: 20
}
