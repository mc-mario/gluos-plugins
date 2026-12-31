# PPL.5 · Markets

How the shots of the visual check were taken, on the plugin `markets` of this checkout, a stand-in for Yahoo
Finance (`stub.py`) and invented values. Only three PNGs are committed (the rest come from the command); with a checkout
of the core:

```sh
docs/shots/ppl-5/run.sh <core checkout> <out dir>
```

`seed.sh` turns the plugin on with five values (a fund, an index, a stock at its high, a stock whose answer then
fails so its row is old, and bitcoin) and reads them twice. The shots are `markets-home-<width>-<theme>.png` (the
whole Home) and `markets-block-<width>-<theme>.png` (the block alone), at 1440 and 390, light and dark. Home also
says *Markets isn't updating* because one value was made to fail: that is the plugin's health line, not a defect.
