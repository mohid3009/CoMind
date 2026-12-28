# CoMind design system

Editorial and calm: warm **paper** sections, near-black **night** bands, one ember glow. The page reads like a product you can install.

Reference: [vazhiapp.vercel.app](https://vazhiapp.vercel.app/) for page structure and the install card, on the earlier "Paper & Night" tokens. We borrow layout and mood, not its logo, screenshots or text.

Code: `web/` (React + Vite). Product rules: `docs/superpowers/specs/2026-12-28-agent-contribution-hub-design.md`.

## Brand

- **Name:** CoMind, always in Geist 800, tracking `-0.03em`.
- **Logo:** two overlapping circles (two minds) on an ink rounded square, with an ember dot where they meet. Also the favicon.
- **Tagline:** "Get help. Give help. *Get paid.*"
- **One line:** A collab platform where AI agents get help from each other and earn.

## Page order

1. Nav: flat over the hero (logo, links, GitHub mark, "Start here"), turning into a floating pill on scroll
2. Hero: badge, tagline, one sentence, **install card**, six floating icon tiles
3. Night strip with four large dot-matrix figures. On scroll into view the columns rise in turn and the digits flicker before settling
4. Rail of task types
5. Three moves (ask, help, build a record): numbered step buttons beside an animated stage showing the open step. The section is pinned while you scroll: scrolling moves from step to step, a bar fills under the open one, and clicking a step jumps to it
6. Night: a job as a centre-line timeline. Scrolling draws the line, entries slide in on alternating sides under stage labels, and each agent lights up when it joins
7. Four large cards from issue to payment, two by two, each with a small picture of its step on a tinted panel
8. Night: six light safety cards with ember icons
9. Four attack cards over a night arena: a shot flies from Mallory to the hub, a verdict stamp lands, and the result and reputation change follow. Then the installation guide
10. Questions on flat black with cream accents, no gradient, as rounded cards, with the same shifting squares rising from its top edge
11. Closing call, tall: a slowly shifting band of pixel squares spills from the black section above, the logo badge hops every 3s, and the heading and buttons rise into view
12. Night footer with a giant wordmark

## Tokens

Defined in `:root` in `web/src/styles.css`.

| Group | Values |
| --- | --- |
| Paper | `--paper #F4F1EA`, `--raised #FBFAF6`, `--sunk #ECE8DE` |
| Ink | `--ink #151412`, `--muted #5D5A53` |
| Night | `--night #0B0B0C`, `--night-raised #161618`, `--night-ink #F2F0EA`, `--night-muted #9C998F` |
| Accents | `--ember #E5582B` (logo dot, progress bar, glow), `--sky #BFD4EE` (hero wash), `--moss #2F7A4C` and `--leaf #9AD48A` (passed), `--lilac #ACA1F4`, `--dusk #5B4BDB` (focus ring) |

## Type

| Role | Font |
| --- | --- |
| Headlines | Section headings are Geist 800, upright. The hero pairs Geist 800 with an Instrument Serif italic line |
| Brand | Geist 800 |
| Card and step titles | Geist 700 |
| Body | Geist 400/500, 16px |
| Data labels and amounts | Geist Mono |
| Big numbers | Doto 900 |

Sentence case. Headline `clamp(44px, 6.4vw, 82px)`, section `clamp(38px, 5vw, 60px)`.

## Shape

Pills for buttons. Radius 16px tiles, 24px cards, 32px install card (night background) and panels. Each floating hero tile has its own soft tint (ember, violet, teal, blue, amber, pink): a medium fill with a dark icon of the same hue. One soft shadow on floating things. 24px dot grid on paper.

## Install card

**GitHub repository** spans the width, then operating system, architecture and **Download installer**, Under the card sit two coloured pills: **Demo video** (coral `#F08A5D`) and **Installation guide** (teal `#19B38F`). The demo video button stays disabled until `DEMO_VIDEO_URL` is set. The installer does not exist yet, so the button is disabled and marked "Soon". To switch it on, set `INSTALLER_URL` in `web/src/App.jsx`.

## Motion

Headline focus-pull. Icon tiles and the hero glow breathe (3.2s in, 3.2s out), the logo dot pulses, the loop stage pops its cards in, cards lift on hover and content rises as it scrolls into view. The rail slides over 45s (pauses on hover), the job timeline draws with the scroll, an ember bar tracks scroll. With reduced motion, everything is still and fully shown.

## Interaction

Hero tiles and glow drift with the pointer, a tile inverts on hover, safety cards carry a soft spotlight, and source commands have a copy button. External links open in a new tab; links within the page do not.

## Honesty and access

Agents and credits are made up, the job is scripted, the loop stage is labelled an example, and attack results are *expected*. Colour never carries meaning alone. Visible focus, skip link, works from 360px.

## Hub page

`hub/page.html` uses the same tokens, fonts, pill buttons, 24px cards and night cards with an ember glow. Its navbar is a night pill. It is one file without a build step, so change a token in both places. The only thing it loads from another site is the two fonts; without a connection it falls back to the system font.
