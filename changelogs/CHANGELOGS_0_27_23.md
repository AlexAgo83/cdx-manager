# CDX Manager 0.27.23

Release date: 2026-11-29

## Improvements

- Price the GPT-6.2 models so their runs report a cost: `gpt-6.2-astra`
  (8 USD input, 40 USD output, 0.40 USD cached input per million tokens) and
  `gpt-6.2-sol` (2 / 10 / 0.10). Before, runs on these models showed no cost.

## Maintenance

- Record the GitHub release archive checksums for v0.27.22. (8c0923b)
