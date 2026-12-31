# PPL.8: the colour of your days, the visual check

```
docs/shots/ppl-8/run.sh <core checkout> <out dir>
```

It starts the core's throwaway server and Vite (`scripts/web-check.sh --worker`) with this checkout's
`plugins/days` as the owner's plugins, writes a year of notes into its database (`seed.py`: December as the
mock's variant C, its tags in the six colours, day pages on the 4th, 7th, 11th, 14th, 16th, 21st, 23rd and
28th, and a reminder due today on *Write the December retro*), turns the plugin on and shoots:

- `home-full-*`: Home at 1440 and 390, light and dark;
- `home-block-*`, `home-hover-*`: the block alone, and hovering the 16th (`steps-home.json` puts a point over
  the day: a frame's content takes no selector);
- `press-pressed-*`: the 16th pressed, which opens its page (`steps-press.json` shrinks the frame so its centre
  is on the band);
- `widget-*`: the widget alone in the widget try's frames, 288 and 358 wide, light and dark (`harness.py`);
- `mock-mes-c*`, `mock-mes-dark-c*`: the mock's variant C, to set beside them.

The date is the machine's: the seed is written for 31 December 2026. Kept here: `home-full-1440-light.png`,
`home-full-390-light.png` and `widget-1440-light.png`.
