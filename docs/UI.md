# UI and channel acceptance

Use this guide for the Flutter app, terminal, chat cards and first contact. The app owns the graphical controls. The server owns the state, available actions and channel adapters. Terminal palettes and action labels live in [terminal.py](../apogeus/channels/terminal.py).

## Components and themes

- Use **Apogeus Design Code v0.2** for the Apogeus and HELION DOMESTIC SYSTEMS visual language, **Apogeus Conversational Design Code v0.1** for dialogs and cards, and **Apogeus First Contact v0.1** for onboarding. Verify the flow against its implementation. Every status, result and action shown needs corresponding system data.
- Trace a defect through its call sites, component variants, states, layout and theme tokens. Fix a shared defect in the shared component. Reuse themed buttons, fields, lists, cards, typography, spacing and radii. Document a new shared variant and its states in the design system. Give a concrete reason for any local override.
- Domestic Computing and Midnight Instrument share geometry and semantic color roles. Orange `brand` marks the main action. Use `data` for links and focus, and accompany `warn` and `error` with text.
- Give every input and selector the same themed field treatment as its neighbors. Check fill, outline, label, focus and the expanded menu at each entry point. The Flutter [field rules](https://github.com/skvipers/apogeus-app/blob/main/AGENTS.md) point to the shared implementation.

## Conversation and first contact

Pinned interactive cards share one 48 logical pixel strip below the header while their original panels are outside the viewport. The strip uses the mini player's surface, one bundled Material icon and a single line of text. Truncated text has a tooltip. The title opens the full card. With several pins, the icon opens the selection menu. A missing summary falls back to the original title and pin. The strip shows the same saved revision as the card, including while offline.

- Preserve essential content and permitted actions in each channel's native presentation and in its text fallback. Keep ordinary replies conversational. A confirmation names the target and consequence, labels the button with the action, and reports what actually happened.
- Keep chat input available during onboarding. Allow optional steps to be skipped and resumed after restart. Readiness and saved preferences must reflect successful checks or writes. Initiative settings preserve the existing permission boundaries. Check the [onboarding state](../bridge/first_contact.py) and [preference handlers](../bridge/first_contact_preferences.py).

Model-authored cards use semantic theme colors for metrics, plots and diagrams. Allow two-column groups to stack on a phone or with larger text. Keep chart values and actions available to assistive technology and in the server's text projection.

## Before accepting a UI change

Reproduce the original scenario and check each usage of the affected component in both themes and across supported sizes. On desktop check 100%, 125% and 150% scaling, long Russian strings, keyboard navigation and visible focus. On narrow screens collapse secondary panels while keeping the text readable. Exercise applicable loading, empty, error and offline states. Minimum contrast is 4.5:1 for text and 3:1 for meaningful control borders.

For a visual regression, compare the rendered component to its approved artwork at normal and high pixel density. Exercise the check against the former implementation before using it as a release check. The app’s [Omi render test](https://github.com/skvipers/apogeus-app/blob/main/test/omi_render_test.dart) covers framing, detail and the supplied SVG sequences.
