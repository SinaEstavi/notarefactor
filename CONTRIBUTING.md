# Contributing

The most useful report is a **false alarm**: two versions that behave the same and are called `NOT A REFACTOR`. Please send
both versions as small files. The next most useful one is a real change that was missed.

```sh
python3 -m unittest discover -s tests       # no packages needed
python3 benchmarks/mutants.py --count 100 --seed 101             # planted changes
python3 benchmarks/mutants.py --count 100 --seed 101 --controls  # harmless edits: every alarm is a bug
python3 benchmarks/unsaid.py --edits 3 --seed 101                # edits anywhere in a file: none may go by without a word
```

Rules of the house: standard library only, Python 3.9 syntax, every fixed false alarm gets a test in
`tests/test_not_fooled.py`, every change that was not mentioned gets one in `tests/whole_files.diff`, and no number goes into
the README unless a command in this repository prints it.
