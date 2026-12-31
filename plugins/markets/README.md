# Markets

The values you follow on Home, each with its price, the day's change and where today stands in the last
52 weeks: a bar from the year's low to its high with today's price as its mark. There is no sparkline: a
figure always comes with its normal.

```
Markets                                      Yesterday's close
Fidelity MSCI World    12,10 ━━━━━━┫ 15,02       14,77 €
Near its high                                      −0,0 %
```

Each row is the value's name over where it sits (*Near its high*, *Near its low* or *In its range*: the top
and the bottom tenth of the year's range are the first two), the year's range (its two ends at three
significant digits, `12,1` and `15,0`, `6,3k`, `61k`), and the price over the day's
change, green for a rise and red for a fall. The block's caption says which close it shows: *Today's close*,
*Yesterday's close*, *Friday's close* or *Close of 25 Dec*. A value that does not answer keeps its last row,
marked *Old · 29 Dec*, and Home says nothing more: the run only counts as failed, with the line *Markets isn't updating*, when no value answered at all (Yahoo is down or every symbol is wrong). A value that never answered has its row too, saying *Yahoo doesn't know this symbol* or *No answer yet*.

## Where the figures come from

One source: **Yahoo Finance's public chart service** (`https://query1.finance.yahoo.com/v8/finance/chart/<symbol>`,
a year of daily candles). It needs no account and no key, and there is no official free quote service to use
instead: Yahoo does not publish terms or limits for it, it is meant for its own pages, and it may change or
refuse requests without notice. The plugin sends one plain request per value, at most three times a day
for what closes, with its own name as the User-Agent and nothing about you. If Yahoo moves the service, the
*Address of the quote service* setting takes the new one.

What is read is the last **close** (never a price mid-session) and the close before it, so the day's change
is between two closes; the year's low and high are the service's own, widened to hold the price. A value
that never closes (a cryptocurrency) shows its latest price and the change since the last daily close.

## Add a value

*Values you follow* in Settings, Plugins, Markets: a **symbol** of Yahoo Finance and the **name** to show.

- **Find a symbol** on [finance.yahoo.com](https://finance.yahoo.com): search the name, open the value and
  copy the symbol after its name, such as `SAN.MC` (Santander in Madrid), `AAPL` or `^GSPC` (an index). A
  cryptocurrency is its pair, such as `BTC-EUR`.
- **A fund** is its Morningstar id with an exchange: search the fund's name or its ISIN (such as
  `IE00BYX5NX33`) and take the result that says *Mutual fund*, such as `0P0001CLDK.F` for Fidelity MSCI World
  (EUR, Frankfurt). The same fund has one listing per exchange: take the one in your own currency.
- Leave the name out and the service's own name is shown.

*Numbers are written* and *The currency sign goes* set the format: `1.234,56` with the sign after the price
gives `88.410 €`, `1,234.56` with it before gives `€88,410`. The sign is the one of the value's own currency.

## When it runs

The server's time zone sets the hours (Settings can move each schedule):

- 07:30 every day, so the caption says *Yesterday's close* (or the weekend's) when you open Home;
- 18:30 and 23:30 on weekdays, after the European and the American markets close;
- every six hours, for the values that never close only.

*Refresh* in the Command Bar reads everything now. Each value's last good answer is kept, so a value Yahoo
does not answer one day still has its row.
